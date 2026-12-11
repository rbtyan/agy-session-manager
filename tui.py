#!/usr/bin/env python3
"""Textual TUI for AGY Session Manager."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Optional

from rich.markup import escape
from rich.text import Text
from textual import events, on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.screen import ModalScreen
from textual.suggester import Suggester
from textual.widgets import Button, Input, Label, ListItem, ListView, Static, TextArea

import data
import i18n
import tmux_ctrl
import version
from i18n import t

SPINNER_RUNNING = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
SPINNER_BG = ["◐", "◓", "◑", "◒"]


def _mk(markup: str) -> Text:
    """Parse Rich markup into a Text object so Textual never misparses trailing backslashes (e.g. D:\\[/])."""
    return Text.from_markup(markup)


def _path_sep_for(raw: str) -> str:
    if os.name == "nt":
        if "/" in raw and "\\" not in raw:
            return "/"
        return "\\"
    return "/"


def _common_dir_prefix(names: list[str]) -> str:
    if not names:
        return ""
    if os.name != "nt":
        return os.path.commonprefix(names)
    lows = [n.lower() for n in names]
    cp = os.path.commonprefix(lows)
    return names[0][: len(cp)]


def list_dir_completions(raw: str, base_dir: str = "") -> tuple[str, str, list[str]]:
    """Return (display_parent, name_prefix, sorted_matching_dirs) for path Tab completion."""
    sep = _path_sep_for(raw)
    if raw == "":
        anchor = Path(base_dir) if (base_dir and Path(base_dir).is_dir()) else Path.home()
        anchor_str = str(anchor)
        if anchor_str in ("/", "\\") or (os.name == "nt" and len(anchor_str) == 3 and anchor_str[1:3] in (":\\", ":/")):
            display_parent = anchor_str
        else:
            display_parent = anchor_str.rstrip("/\\") + sep
        search_dir = anchor
        name_prefix = ""
    elif raw == "~":
        return ("", "~", ["~"])
    elif raw.startswith(("~/", "~\\")):
        rel = raw[2:]
        last_sep = max(rel.rfind("/"), rel.rfind("\\"))
        if last_sep >= 0:
            sub_parent = rel[:last_sep]
            name_prefix = rel[last_sep + 1 :]
            search_dir = Path.home() / sub_parent
            display_parent = f"~{sep}{sub_parent}{sep}"
        else:
            name_prefix = rel
            search_dir = Path.home()
            display_parent = f"~{sep}"
    elif os.name == "nt" and len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha():
        drive = raw[:2]
        rest = raw[2:]
        if not rest or rest in ("\\", "/"):
            search_dir = Path(f"{drive}\\")
            display_parent = f"{drive}{sep}"
            name_prefix = ""
        else:
            last_sep = max(raw.rfind("\\"), raw.rfind("/"))
            if last_sep <= 2:
                search_dir = Path(f"{drive}\\")
                display_parent = f"{drive}{sep}"
                name_prefix = rest.lstrip("\\/")
            else:
                parent_part = raw[:last_sep]
                name_prefix = raw[last_sep + 1 :]
                search_dir = Path(parent_part)
                display_parent = f"{parent_part}{sep}"
    elif raw.startswith("/"):
        if raw == "/":
            search_dir = Path("/")
            display_parent = "/"
            name_prefix = ""
        else:
            parent_part, name_prefix = raw.rsplit("/", 1)
            search_dir = Path(parent_part or "/")
            display_parent = f"{parent_part}/"
    else:
        anchor = Path(base_dir) if (base_dir and Path(base_dir).is_dir()) else Path.cwd()
        last_sep = max(raw.rfind("/"), raw.rfind("\\"))
        if last_sep >= 0:
            parent_part = raw[:last_sep]
            name_prefix = raw[last_sep + 1 :]
            search_dir = anchor / parent_part
            display_parent = f"{parent_part}{sep}"
        else:
            name_prefix = raw
            search_dir = anchor
            display_parent = ""

    matches: list[str] = []
    prefix_cmp = name_prefix.lower() if os.name == "nt" else name_prefix
    try:
        with os.scandir(search_dir) as entries:
            for entry in entries:
                try:
                    if not entry.is_dir(follow_symlinks=True):
                        continue
                except OSError:
                    continue
                name = entry.name
                if name.startswith(".") and not name_prefix.startswith("."):
                    continue
                name_cmp = name.lower() if os.name == "nt" else name
                if name_cmp.startswith(prefix_cmp):
                    matches.append(name)
    except OSError:
        return (display_parent, name_prefix, [])

    matches.sort(key=lambda n: (n.lower(), n))
    return (display_parent, name_prefix, matches)


def _format_completion_hint(matches: list[str], active_idx: int) -> str:
    if not matches:
        return t("cwd_no_match")
    max_show = 8
    total = len(matches)
    if total <= max_show:
        start, end = 0, total
    else:
        center = active_idx if active_idx >= 0 else 0
        start = max(0, min(center - max_show // 2, total - max_show))
        end = start + max_show
    parts: list[str] = []
    if start > 0:
        parts.append("[#94a3b8]…[/]")
    trail = os.sep
    for i in range(start, end):
        label = escape(matches[i] + trail)
        if i == active_idx:
            parts.append(f"[bold #0f172a on #38bdf8] {label} [/]")
        else:
            parts.append(f"[#e2e8f0]{label}[/]")
    remaining = total - end
    if remaining > 0:
        parts.append(t("cwd_more_matches", n=remaining))
    return "  ".join(parts)


class DirectorySuggester(Suggester):
    """Inline ghost-text directory suggester for PathInput."""

    def __init__(self, base_dir: str = "") -> None:
        super().__init__(use_cache=False, case_sensitive=(os.name != "nt"))
        self.base_dir = base_dir

    async def get_suggestion(self, value: str) -> Optional[str]:
        if not value:
            return None
        sep = _path_sep_for(value)
        if value == "~":
            return f"~{sep}"
        display_parent, name_prefix, matches = list_dir_completions(value, self.base_dir)
        if not matches:
            return None
        if len(matches) == 1:
            candidate = f"{display_parent}{matches[0]}{sep}"
        else:
            common = _common_dir_prefix(matches)
            if len(common) > len(name_prefix):
                candidate = f"{display_parent}{common}"
            else:
                candidate = f"{display_parent}{matches[0]}{sep}"
        starts = (
            candidate.lower().startswith(value.lower())
            if os.name == "nt"
            else candidate.startswith(value)
        )
        if starts and candidate != value:
            return candidate
        return None


class PathInput(Input):
    """Directory path input with shell-style Tab auto-completion and candidate cycling."""

    def __init__(self, *args, base_dir: str = "", **kwargs) -> None:
        kwargs.setdefault("suggester", DirectorySuggester(base_dir=base_dir))
        super().__init__(*args, **kwargs)
        self.base_dir = base_dir
        self._cycle_parent: str = ""
        self._cycle_matches: list[str] = []
        self._cycle_index: int = -1
        self._last_completed_value: Optional[str] = None

    def reset_completion_state(self) -> None:
        self._cycle_parent = ""
        self._cycle_matches = []
        self._cycle_index = -1
        self._last_completed_value = None

    def complete_path(self, reverse: bool = False) -> tuple[bool, Optional[str]]:
        """Perform Tab directory completion. Returns (changed_or_handled, hint_markup_or_None)."""
        cur = self.value
        sep = _path_sep_for(cur)
        if (
            self._cycle_matches
            and self._last_completed_value is not None
            and cur == self._last_completed_value
        ):
            step = -1 if reverse else 1
            if self._cycle_index < 0:
                self._cycle_index = len(self._cycle_matches) - 1 if reverse else 0
            else:
                self._cycle_index = (self._cycle_index + step) % len(self._cycle_matches)
            csep = _path_sep_for(self._cycle_parent)
            chosen = f"{self._cycle_parent}{self._cycle_matches[self._cycle_index]}{csep}"
            self._apply_value(chosen)
            return True, _format_completion_hint(self._cycle_matches, self._cycle_index)

        display_parent, name_prefix, matches = list_dir_completions(cur, self.base_dir)
        if not matches:
            self.reset_completion_state()
            return True, _format_completion_hint([], -1)

        if len(matches) == 1:
            self.reset_completion_state()
            completed = f"{display_parent}{matches[0]}{sep}"
            self._apply_value(completed)
            return True, None

        common = _common_dir_prefix(matches)
        self._cycle_parent = display_parent
        self._cycle_matches = matches
        if len(common) > len(name_prefix):
            self._cycle_index = -1
            completed = f"{display_parent}{common}"
            self._apply_value(completed)
            return True, _format_completion_hint(matches, -1)

        self._cycle_index = len(matches) - 1 if reverse else 0
        completed = f"{display_parent}{matches[self._cycle_index]}{sep}"
        self._apply_value(completed)
        return True, _format_completion_hint(matches, self._cycle_index)

    def _apply_value(self, new_value: str) -> None:
        self._last_completed_value = new_value
        self.value = new_value
        self.cursor_position = len(new_value)


class QuickChatInput(Input):
    """Bottom input bar in the manager screen to start a new session directly."""

    def on_key(self, event: events.Key) -> None:
        if event.key == "up":
            event.prevent_default()
            event.stop()
            self.app.query_one("#session-list", ListView).focus()


def _split_workspace_label(norm_path: str) -> tuple[str, str]:
    """Return (folder_display_name, shortened_full_path) for workspace rows."""
    if not norm_path:
        return (t("ws_no_workspace"), "")
    home = data.normalize_workspace_path(str(Path.home()))
    if os.path.normcase(norm_path) == os.path.normcase(home):
        return ("~", "")
    if norm_path in ("/", "\\"):
        return (norm_path, "")
    p = Path(norm_path)
    name = p.name or norm_path
    parent_str = str(p.parent)
    if parent_str == norm_path:
        return (name, "")
    short_full = data.shorten_path(norm_path, 34)
    if short_full == name:
        return (name, "")
    return (name, short_full)


class KnownWorkspaceItem(ListItem):
    """Row inside NewSessionModal representing a known/pinned workspace."""

    def __init__(self, summary: Optional[data.WorkspaceSummary], empty_label: str = "") -> None:
        super().__init__()
        self.summary = summary
        if summary is None:
            self.disabled = True
            self._text = empty_label
        else:
            name, parent_short = _split_workspace_label(summary.norm_path)
            pin = "[bold #facc15]★ [/]" if summary.pinned else ""
            cur = "[bold #4ade80]● [/]" if summary.is_current else ""
            name_style = "bold #facc15" if summary.pinned else "bold #7dd3fc"
            parent_bit = f" [#94a3b8]{escape(parent_short)}[/]" if parent_short else ""
            cnt_bit = f" [#cbd5e1]· {t('ws_count_badge', n=summary.session_count)}[/]" if summary.session_count else ""
            self._text = f"{cur}{pin}[{name_style}]{escape(name)}[/]{parent_bit}{cnt_bit}"

    def compose(self) -> ComposeResult:
        yield Static(_mk(self._text))


class NewSessionModal(ModalScreen[Optional[tuple[str, str]]]):
    """Modal to launch a new agy session with known-workspace picker & Tab path completion."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(
        self,
        default_cwd: str,
        known_workspaces: Optional[list[data.WorkspaceSummary]] = None,
    ) -> None:
        super().__init__()
        self.default_cwd = default_cwd
        self.known_workspaces: list[data.WorkspaceSummary] = known_workspaces or []
        self._list_synced_value: Optional[str] = None
        self._rebuilding_ws: bool = False

    def compose(self) -> ComposeResult:
        with Container(id="new-modal-box"):
            yield Label(t("modal_new_title"), classes="modal-title")
            yield Label(t("modal_new_cwd"), classes="modal-label")
            yield PathInput(
                value=self.default_cwd,
                base_dir=self.default_cwd,
                id="cwd-input",
                placeholder=(r"C:\path\to\workspace" if os.name == "nt" else "/path/to/workspace"),
                select_on_focus=False,
            )
            yield Static("", id="cwd-completions", markup=True)
            if self.known_workspaces:
                yield Label(t("modal_new_known_dirs"), classes="modal-label")
                yield ListView(id="known-ws-list")
            yield Label(t("modal_new_args"), classes="modal-label")
            yield Input(value="", id="args-input", placeholder="--model ... --mode ...")
            with Horizontal(classes="modal-buttons"):
                yield Button(t("btn_launch"), variant="primary", id="launch-btn")
                yield Button(t("btn_cancel"), id="cancel-btn")

    def on_mount(self) -> None:
        if self.known_workspaces:
            self._populate_known_workspaces("")
        inp = self.query_one("#cwd-input", PathInput)
        inp.focus()
        inp.cursor_position = len(inp.value)

    def _populate_known_workspaces(self, query: str) -> None:
        if not self.known_workspaces:
            return
        lv = self.query_one("#known-ws-list", ListView)
        q = query.strip()
        if not q or q == self.default_cwd:
            matched = list(self.known_workspaces)
        else:
            q_low = q.lower()
            q_exp = os.path.expanduser(q).lower()
            matched = [
                w
                for w in self.known_workspaces
                if q_low in w.norm_path.lower()
                or q_exp in w.norm_path.lower()
                or q_low in data.shorten_path(w.norm_path, 60).lower()
            ]
        self._rebuilding_ws = True
        try:
            lv.clear()
            if matched:
                for w in matched[:30]:
                    lv.append(KnownWorkspaceItem(w))
            else:
                lv.append(KnownWorkspaceItem(None, empty_label=t("modal_new_no_known_dirs")))
        finally:
            self._rebuilding_ws = False

    def _known_ws_has_items(self) -> bool:
        if not self.known_workspaces:
            return False
        lv = self.query_one("#known-ws-list", ListView)
        return any(isinstance(c, KnownWorkspaceItem) and not c.disabled for c in lv.children)

    def _sync_cwd_from_item(self, item: KnownWorkspaceItem) -> None:
        if item.summary is None:
            return
        cwd_inp = self.query_one("#cwd-input", PathInput)
        val = item.summary.norm_path
        self._list_synced_value = val
        cwd_inp.reset_completion_state()
        self._set_completion_hint(None)
        cwd_inp.value = val
        cwd_inp.cursor_position = len(val)

    def _set_completion_hint(self, markup_text: Optional[str]) -> None:
        hint = self.query_one("#cwd-completions", Static)
        if markup_text:
            hint.update(_mk(markup_text))
            hint.add_class("visible")
        else:
            hint.update("")
            hint.remove_class("visible")

    def on_key(self, event: events.Key) -> None:
        cwd_inp = self.query_one("#cwd-input", PathInput)
        args_inp = self.query_one("#args-input", Input)
        ws_lv = self.query_one("#known-ws-list", ListView) if self.known_workspaces else None

        if cwd_inp.has_focus:
            if event.key == "tab":
                event.prevent_default()
                event.stop()
                _, hint_text = cwd_inp.complete_path(reverse=False)
                self._set_completion_hint(hint_text)
                return
            if event.key == "shift+tab" and cwd_inp._cycle_matches:
                event.prevent_default()
                event.stop()
                _, hint_text = cwd_inp.complete_path(reverse=True)
                self._set_completion_hint(hint_text)
                return
            if event.key == "down":
                event.prevent_default()
                event.stop()
                if ws_lv is not None and self._known_ws_has_items():
                    ws_lv.index = 0
                    ws_lv.focus()
                    cur = ws_lv.highlighted_child
                    if isinstance(cur, KnownWorkspaceItem):
                        self._sync_cwd_from_item(cur)
                else:
                    args_inp.focus()
                return
        elif ws_lv is not None and ws_lv.has_focus:
            if event.key == "up" and (ws_lv.index is None or ws_lv.index <= 0):
                event.prevent_default()
                event.stop()
                cwd_inp.focus()
                cwd_inp.cursor_position = len(cwd_inp.value)
                return
            if event.key == "down" and ws_lv.index is not None and ws_lv.index >= len(ws_lv.children) - 1:
                event.prevent_default()
                event.stop()
                args_inp.focus()
                return
            if event.key == "tab":
                event.prevent_default()
                event.stop()
                args_inp.focus()
                return
        elif args_inp.has_focus and event.key == "up":
            event.prevent_default()
            event.stop()
            if ws_lv is not None and self._known_ws_has_items():
                ws_lv.index = len(ws_lv.children) - 1
                ws_lv.focus()
                cur = ws_lv.highlighted_child
                if isinstance(cur, KnownWorkspaceItem):
                    self._sync_cwd_from_item(cur)
            else:
                cwd_inp.focus()
                cwd_inp.cursor_position = len(cwd_inp.value)
            return

    @on(ListView.Highlighted, "#known-ws-list")
    def _on_ws_highlighted(self, event: ListView.Highlighted) -> None:
        if self._rebuilding_ws:
            return
        if isinstance(event.item, KnownWorkspaceItem) and not event.item.disabled:
            ws_lv = self.query_one("#known-ws-list", ListView)
            if ws_lv.has_focus:
                self._sync_cwd_from_item(event.item)

    @on(ListView.Selected, "#known-ws-list")
    def _on_ws_selected(self, event: ListView.Selected) -> None:
        if isinstance(event.item, KnownWorkspaceItem) and not event.item.disabled:
            self._sync_cwd_from_item(event.item)
            self._launch()

    @on(Input.Changed, "#cwd-input")
    def _on_cwd_changed(self, event: Input.Changed) -> None:
        cwd_inp = self.query_one("#cwd-input", PathInput)
        if self._list_synced_value is not None and event.value == self._list_synced_value:
            self._list_synced_value = None
            return
        self._list_synced_value = None
        if event.value != cwd_inp._last_completed_value:
            cwd_inp.reset_completion_state()
            self._set_completion_hint(None)
        if self.known_workspaces:
            self._populate_known_workspaces(event.value)

    def action_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#cancel-btn")
    def _cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#launch-btn")
    def _launch(self) -> None:
        raw_cwd = self.query_one("#cwd-input", PathInput).value.strip() or self.default_cwd
        expanded = os.path.expanduser(raw_cwd)
        if not os.path.isabs(expanded):
            expanded = os.path.join(self.default_cwd, expanded)
        cwd = os.path.normpath(expanded)
        if not os.path.isdir(cwd):
            self.notify(t("notify_cwd_invalid", path=cwd), severity="error")
            return
        args = self.query_one("#args-input", Input).value.strip()
        self.dismiss((cwd, args))

    @on(Input.Submitted)
    def _submit(self) -> None:
        self._launch()


class RenameModal(ModalScreen[Optional[str]]):
    """Modal to rename a session (saved as sidecar alias)."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, current_name: str) -> None:
        super().__init__()
        self.current_name = current_name

    def compose(self) -> ComposeResult:
        with Container(id="modal-box"):
            yield Label(t("modal_rename_title"), classes="modal-title")
            yield Input(value=self.current_name, id="rename-input")
            with Horizontal(classes="modal-buttons"):
                yield Button(t("btn_save"), variant="primary", id="save-btn")
                yield Button(t("btn_cancel"), id="cancel-btn")

    def on_mount(self) -> None:
        inp = self.query_one("#rename-input", Input)
        inp.focus()

    def action_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#cancel-btn")
    def _cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#save-btn")
    def _save(self) -> None:
        val = self.query_one("#rename-input", Input).value
        self.dismiss(val)

    @on(Input.Submitted)
    def _submit(self) -> None:
        self._save()


class SendMessageModal(ModalScreen[Optional[str]]):
    """Modal to send a message to one or more sessions."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, target_summary: str, initial_text: str = "") -> None:
        super().__init__()
        self.target_summary = target_summary
        self.initial_text = initial_text

    def compose(self) -> ComposeResult:
        with Container(id="modal-box"):
            yield Label(t("modal_msg_title"), classes="modal-title")
            yield Label(self.target_summary, classes="modal-label", markup=False)
            yield Input(
                value=self.initial_text,
                id="msg-input",
                placeholder=t("modal_msg_placeholder"),
            )
            with Horizontal(classes="modal-buttons"):
                yield Button(t("btn_send"), variant="primary", id="send-btn")
                yield Button(t("btn_cancel"), id="cancel-btn")

    def on_mount(self) -> None:
        self.query_one("#msg-input", Input).focus()

    def action_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#cancel-btn")
    def _cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#send-btn")
    def _send(self) -> None:
        val = self.query_one("#msg-input", Input).value.strip()
        self.dismiss(val if val else None)

    @on(Input.Submitted)
    def _submit(self) -> None:
        self._send()


class HandoverTargetItem(ListItem):
    """Target session option inside HandoverModal."""

    def __init__(self, session: data.SessionInfo) -> None:
        super().__init__()
        self.session = session
        if session.tmux_window_id:
            tag = t("tag_active")
        elif session.is_externally_locked:
            tag = t("tag_external")
        else:
            tag = t("tag_history")
        ws = escape(data.shorten_path(session.workspace_path, 26))
        self._text = f"[bold #ffffff]{escape(session.display_title)}[/] {tag} [#94a3b8]· {ws}[/]"

    def compose(self) -> ComposeResult:
        yield Static(_mk(self._text))


class HandoverModal(ModalScreen[Optional[tuple[str, str]]]):
    """Modal to pick a target session and edit handover context before sending."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        Binding("ctrl+s", "confirm_send", "Send", priority=True),
    ]

    def __init__(
        self,
        source: data.SessionInfo,
        targets: list[data.SessionInfo],
        initial_context: str,
    ) -> None:
        super().__init__()
        self.source = source
        self.targets = targets
        self.initial_context = initial_context

    def compose(self) -> ComposeResult:
        with Container(id="handover-modal-box"):
            yield Label(t("modal_handover_title"), classes="modal-title")
            yield Label(
                t("modal_handover_from", title=self.source.display_title, cid=self.source.conversation_id[:8]),
                classes="modal-label",
                markup=False,
            )
            yield Label(t("modal_handover_pick"), classes="modal-label")
            yield ListView(
                *[HandoverTargetItem(s) for s in self.targets],
                id="handover-targets",
            )
            yield Label(t("modal_handover_edit"), classes="modal-label")
            yield TextArea(self.initial_context, id="handover-text")
            with Horizontal(classes="modal-buttons"):
                yield Button(t("btn_send_handover"), variant="primary", id="handover-send-btn")
                yield Button(t("btn_cancel_esc"), id="cancel-btn")

    def on_mount(self) -> None:
        lv = self.query_one("#handover-targets", ListView)
        if self.targets:
            lv.index = 0
        lv.focus()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def action_confirm_send(self) -> None:
        lv = self.query_one("#handover-targets", ListView)
        cur = lv.highlighted_child
        if not isinstance(cur, HandoverTargetItem):
            return
        text = self.query_one("#handover-text", TextArea).text.strip()
        if not text:
            self.notify(t("notify_handover_empty"), severity="warning")
            return
        self.dismiss((cur.session.conversation_id, text))

    @on(ListView.Selected, "#handover-targets")
    def _on_target_enter(self) -> None:
        self.query_one("#handover-text", TextArea).focus()

    @on(Button.Pressed, "#cancel-btn")
    def _cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#handover-send-btn")
    def _send(self) -> None:
        self.action_confirm_send()


class SplitOptionItem(ListItem):
    """Option row inside SplitTargetModal (either a session or an unsplit action)."""

    def __init__(self, value: str, markup_text: str) -> None:
        super().__init__()
        self.value = value
        self._text = markup_text

    def compose(self) -> ComposeResult:
        yield Static(_mk(self._text))


class SplitTargetModal(ModalScreen[Optional[str]]):
    """Modal to pick the second session for side-by-side tmux split view."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(
        self,
        first: data.SessionInfo,
        targets: list[data.SessionInfo],
        can_unsplit: bool = False,
    ) -> None:
        super().__init__()
        self.first = first
        self.targets = targets
        self.can_unsplit = can_unsplit

    def compose(self) -> ComposeResult:
        items: list[SplitOptionItem] = []
        if self.can_unsplit:
            items.append(
                SplitOptionItem(
                    "__unsplit__",
                    t("split_unsplit_opt"),
                )
            )
        for s in self.targets:
            if s.tmux_window_id:
                tag = t("tag_active")
            elif s.is_externally_locked:
                tag = t("tag_external")
            else:
                tag = t("tag_history")
            ws = escape(data.shorten_path(s.workspace_path, 26))
            items.append(
                SplitOptionItem(
                    s.conversation_id,
                    f"[bold #ffffff]{escape(s.display_title)}[/] {tag} [#94a3b8]· {ws}[/]",
                )
            )
        with Container(id="split-modal-box"):
            yield Label(t("modal_split_title"), classes="modal-title")
            yield Label(
                t("modal_split_left", title=self.first.display_title, cid=self.first.conversation_id[:8]),
                classes="modal-label",
                markup=False,
            )
            yield Label(t("modal_split_pick"), classes="modal-label")
            yield ListView(*items, id="split-targets")
            with Horizontal(classes="modal-buttons"):
                yield Button(t("btn_open_split"), variant="primary", id="split-open-btn")
                yield Button(t("btn_cancel_esc"), id="cancel-btn")

    def on_mount(self) -> None:
        lv = self.query_one("#split-targets", ListView)
        if lv.children:
            lv.index = 0
        lv.focus()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def _confirm(self) -> None:
        lv = self.query_one("#split-targets", ListView)
        cur = lv.highlighted_child
        if isinstance(cur, SplitOptionItem):
            self.dismiss(cur.value)

    @on(ListView.Selected, "#split-targets")
    def _on_pick(self) -> None:
        self._confirm()

    @on(Button.Pressed, "#split-open-btn")
    def _on_btn(self) -> None:
        self._confirm()

    @on(Button.Pressed, "#cancel-btn")
    def _cancel(self) -> None:
        self.dismiss(None)


class SessionListItem(ListItem):
    """Single row representing a workspace group header, an active tmux session, or a history session."""

    def __init__(
        self,
        key_id: str,
        session: Optional[data.SessionInfo] = None,
        unlinked_window: Optional[tmux_ctrl.TmuxSessionWindow] = None,
        section_header: Optional[str] = None,
        workspace_group: Optional[data.WorkspaceGroup] = None,
        collapsed: bool = False,
        group_sel_state: str = "none",
        in_workspace_group: bool = False,
        selected: bool = False,
        tree_prefix: str = "",
    ) -> None:
        super().__init__()
        self.key_id = key_id
        self.session = session
        self.unlinked_window = unlinked_window
        self.section_header = section_header
        self.workspace_group = workspace_group
        self.collapsed = collapsed
        self.group_sel_state = group_sel_state
        self.in_workspace_group = in_workspace_group
        self.is_multi_selected = selected
        self.tree_prefix = tree_prefix
        if section_header is not None:
            self.disabled = True
            self.add_class("section-row")
        if workspace_group is not None:
            self.add_class("ws-group-row")
        if selected:
            self.add_class("is-selected")
        self._label = Static("", markup=True, classes="row-text")

    def apply_spec(self, spec: dict, frame: int) -> None:
        """Refresh this row in place from a new spec (same key_id), avoiding a list rebuild."""
        self.session = spec.get("session")
        self.unlinked_window = spec.get("unlinked_window")
        self.section_header = spec.get("section_header")
        self.workspace_group = spec.get("workspace_group")
        self.collapsed = bool(spec.get("collapsed", False))
        self.group_sel_state = str(spec.get("group_sel_state", "none"))
        self.in_workspace_group = bool(spec.get("in_workspace_group", False))
        self.tree_prefix = spec.get("tree_prefix", "")
        if self.workspace_group is not None:
            self.add_class("ws-group-row")
        else:
            self.remove_class("ws-group-row")
        self.set_multi_selected(bool(spec.get("selected", False)), frame)

    def set_group_sel_state(self, state: str, frame: int) -> None:
        self.group_sel_state = state
        self.render_row(frame)

    def set_multi_selected(self, selected: bool, frame: int) -> None:
        self.is_multi_selected = selected
        if selected:
            self.add_class("is-selected")
        else:
            self.remove_class("is-selected")
        self.render_row(frame)

    def compose(self) -> ComposeResult:
        yield self._label

    def on_mount(self) -> None:
        self.render_row(0)

    def render_row(self, frame: int) -> None:
        if self.section_header is not None:
            self._label.update(_mk(f"[bold #cbd5e1]{escape(self.section_header)}[/]"))
            return

        if self.workspace_group is not None:
            g = self.workspace_group
            arrow = "▸" if self.collapsed else "▾"
            if self.group_sel_state == "all":
                chk = "[bold #fb7185]\\[✓][/] "
            elif self.group_sel_state == "partial":
                chk = "[bold #facc15]\\[~][/] "
            else:
                chk = ""
            pin = "[bold #facc15]★ [/]" if g.pinned else ""
            name, parent_short = _split_workspace_label(g.norm_path)
            if not g.norm_path:
                name_part = f"[bold #cbd5e1]{escape(name)}[/]"
            elif not g.exists:
                name_part = f"[bold #fb7185]{escape(name)}[/] [#fda4af]{escape(t('ws_missing_tag'))}[/]"
            elif g.pinned:
                name_part = f"[bold #facc15]{escape(name)}[/]"
            else:
                name_part = f"[bold #7dd3fc]{escape(name)}[/]"

            badges: list[str] = []
            if g.waiting_count > 0:
                blink = (frame // 4) % 2 == 0
                w_style = "bold #ffffff on #be123c" if blink else "bold #facc15"
                badges.append(f"[{w_style}]⚠{g.waiting_count}[/]")
            if g.running_count > 0:
                spin = SPINNER_RUNNING[frame % len(SPINNER_RUNNING)]
                badges.append(f"[bold #2dd4bf]{spin}{g.running_count}[/]")
            idle_active = max(0, g.active_count - g.waiting_count - g.running_count)
            if idle_active > 0:
                badges.append(f"[bold #4ade80]●{idle_active}[/]")
            badges.append(f"[#cbd5e1]({g.total_count})[/]")
            badge_str = " ".join(badges)
            parent_bit = f"  [#94a3b8]{escape(parent_short)}[/]" if parent_short else ""
            self._label.update(_mk(f"{chk}[bold #cbd5e1]{arrow}[/] {pin}{name_part}  {badge_str}{parent_bit}"))
            return

        indent = "  " if self.in_workspace_group else ""

        if self.unlinked_window is not None:
            w = self.unlinked_window
            title = escape(w.title or w.window_name)
            if w.waiting_for_user:
                blink = (frame // 4) % 2 == 0
                icon = "[bold #ffffff on #be123c]⚠[/]" if blink else "[bold #facc15]⚠[/]"
                tag = f"[bold #fb7185]{t('badge_waiting')}[/]"
            else:
                icon = "[bold #38bdf8]●[/]"
                tag = f"[#7dd3fc]{t('badge_new_window')}[/]"
            if self.in_workspace_group:
                self._label.update(
                    _mk(
                        f"{indent}{icon} [bold #ffffff]{title}[/] {tag}\n"
                        f"{indent}  [#94a3b8]{escape(w.window_name)}[/]"
                    )
                )
            else:
                ws = data.shorten_path(w.cwd, 34)
                self._label.update(
                    _mk(
                        f"{icon} [bold #ffffff]{title}[/] {tag}\n"
                        f"  [#94a3b8]{escape(ws)}[/]"
                    )
                )
            return

        assert self.session is not None
        s = self.session
        kind = s.state_kind
        if kind == "waiting":
            blink = (frame // 4) % 2 == 0
            icon = "[bold #ffffff on #be123c]⚠[/]" if blink else "[bold #facc15]⚠[/]"
            badge = f"[bold #fb7185]{t('badge_waiting')}[/]"
        elif kind == "running":
            icon = f"[bold #2dd4bf]{SPINNER_RUNNING[frame % len(SPINNER_RUNNING)]}[/]"
            badge = f"[bold #2dd4bf]{t('badge_running')}[/]"
        elif kind == "background":
            icon = f"[bold #facc15]{SPINNER_BG[frame % len(SPINNER_BG)]}[/]"
            badge = f"[bold #facc15]{t('badge_bg')}[/]"
        elif kind == "active_idle":
            icon = "[bold #4ade80]●[/]"
            badge = f"[bold #4ade80]{t('badge_active')}[/]"
        elif kind == "external_idle":
            icon = "[bold #d8b4fe]◉[/]"
            badge = f"[#d8b4fe]{t('badge_open')}[/]"
        else:
            icon = "[#94a3b8]○[/]"
            badge = ""

        chk = "[bold #fb7185]\\[✓][/] " if self.is_multi_selected else ""
        pin = "[bold #facc15]★ [/]" if s.pinned else ""
        title = escape(s.display_title)
        agent_tag = f" [#d8b4fe]({escape(s.agent_name)})[/]" if s.agent_name else ""
        prefix_str = f"[#94a3b8]{escape(self.tree_prefix)}[/]" if self.tree_prefix else ""
        sub_indent = " " * len(self.tree_prefix)
        rel = data.format_relative_time(s.last_modified_ts)
        split_tag = f"[#7dd3fc]{t('badge_split')}[/]" if s.tmux_window_panes > 1 else ""
        if self.in_workspace_group:
            meta_bits = [b for b in [badge, split_tag, rel, t("steps", n=s.step_count)] if b]
        else:
            ws = escape(data.shorten_path(s.workspace_path, 32))
            meta_bits = [b for b in [badge, split_tag, rel, t("steps", n=s.step_count), ws] if b]
        meta_line = " [#64748b]·[/] ".join(meta_bits)
        self._label.update(
            _mk(
                f"{indent}{chk}{prefix_str}{icon} {pin}[bold #ffffff]{title}[/]{agent_tag}\n"
                f"{indent}{sub_indent}  [#cbd5e1]{meta_line}[/]"
            )
        )


class AgySessionManagerApp(App):
    """Interactive AGY Session Manager TUI."""

    TITLE = "AGY Session Manager"

    CSS = """
    * {
        scrollbar-background: ansi_default;
        scrollbar-background-hover: ansi_default;
        scrollbar-background-active: ansi_default;
        scrollbar-color: #64748b;
        scrollbar-color-hover: #94a3b8;
        scrollbar-color-active: #e2e8f0;
        scrollbar-size-vertical: 1;
    }
    Screen {
        background: ansi_default;
        color: #f8fafc;
    }
    #top-bar {
        height: 2;
        background: ansi_default;
        border-bottom: solid #64748b;
        padding: 0 1;
        align: left middle;
    }
    #brand {
        width: auto;
        color: #ffffff;
        text-style: bold;
        padding-right: 2;
    }
    #scope-badge {
        width: auto;
        color: #4ade80;
        padding-right: 2;
    }
    #hint-badge {
        width: 1fr;
        text-align: right;
        color: #cbd5e1;
    }
    #search-bar {
        height: 3;
        background: ansi_default;
        border-bottom: solid #64748b;
        padding: 0 1;
        display: none;
    }
    #search-bar:focus-within {
        border-bottom: solid #38bdf8;
    }
    #search-bar.visible {
        display: block;
    }
    #search-input {
        border: none;
        background: ansi_default;
        background-tint: transparent;
        color: #ffffff;
    }
    #search-input:focus {
        background: ansi_default;
        background-tint: transparent;
    }
    #search-input > .input--placeholder {
        color: #94a3b8;
        text-style: none;
    }
    #main-body {
        height: 1fr;
        background: ansi_default;
    }
    #left-pane {
        width: 46%;
        border-right: solid #64748b;
        height: 1fr;
        background: ansi_default;
    }
    #session-list {
        background: ansi_default;
        background-tint: transparent;
        height: 1fr;
    }
    #session-list:focus {
        background: ansi_default;
        background-tint: transparent;
    }
    #session-list > ListItem {
        padding: 0 1;
        height: auto;
        background: ansi_default;
        border-left: blank;
    }
    #session-list > ListItem.-hovered {
        background: #172554;
    }
    #session-list > ListItem.-highlight {
        background: #1e293b;
        border-left: thick #94a3b8;
    }
    #session-list:focus > ListItem.-highlight {
        background: #1e3a5f;
        border-left: thick #38bdf8;
    }
    #session-list > ListItem.is-selected {
        background: #4c1d2e;
        border-left: thick #fb7185;
    }
    #session-list > ListItem.is-selected.-highlight,
    #session-list:focus > ListItem.is-selected.-highlight {
        background: #6b213a;
        border-left: thick #38bdf8;
    }
    #session-list > ListItem.section-row {
        background: ansi_default;
        border-left: none;
        padding: 0 1;
        height: 1;
    }
    #session-list > ListItem.ws-group-row {
        background: ansi_default;
        border-left: blank;
        padding: 0 1;
        height: 1;
    }
    #session-list > ListItem.ws-group-row.-highlight {
        background: #1e293b;
        border-left: thick #94a3b8;
    }
    #session-list:focus > ListItem.ws-group-row.-highlight {
        background: #1e3a5f;
        border-left: thick #38bdf8;
    }
    #right-pane {
        width: 54%;
        height: 1fr;
        padding: 1 2;
        background: ansi_default;
    }
    #preview-header {
        height: auto;
        border-bottom: solid #64748b;
        padding-bottom: 1;
        margin-bottom: 1;
    }
    #preview-scroll {
        height: 1fr;
        background: ansi_default;
    }
    #preview-body {
        height: auto;
    }
    ModalScreen {
        align: center middle;
        background: rgba(0, 0, 0, 0.78);
    }
    #modal-box {
        width: 68;
        height: auto;
        background: #1e293b;
        border: round #94a3b8;
        padding: 1 2;
    }
    #new-modal-box {
        width: 78;
        height: auto;
        max-height: 90%;
        background: #1e293b;
        border: round #94a3b8;
        padding: 1 2;
    }
    #known-ws-list {
        height: 6;
        background: #0f172a;
        background-tint: transparent;
        border: solid #64748b;
        margin-top: 0;
    }
    #known-ws-list:focus {
        border: solid #38bdf8;
        background-tint: transparent;
    }
    #known-ws-list > ListItem {
        padding: 0 1;
        height: 1;
        background: transparent;
    }
    #known-ws-list > ListItem.-highlight,
    #known-ws-list:focus > ListItem.-highlight {
        background: #1e3a5f;
    }
    #handover-modal-box {
        width: 86;
        height: auto;
        max-height: 90%;
        background: #1e293b;
        border: round #94a3b8;
        padding: 1 2;
    }
    #handover-targets {
        height: 7;
        background: #0f172a;
        background-tint: transparent;
        border: solid #64748b;
        margin-top: 1;
    }
    #handover-targets:focus {
        border: solid #38bdf8;
        background-tint: transparent;
    }
    #handover-targets > ListItem {
        background: transparent;
    }
    #handover-targets > ListItem.-highlight,
    #handover-targets:focus > ListItem.-highlight {
        background: #1e3a5f;
    }
    #handover-text {
        height: 11;
        margin-top: 1;
        background: #0f172a;
        border: solid #64748b;
        color: #f8fafc;
    }
    #handover-text:focus {
        border: solid #38bdf8;
    }
    #split-modal-box {
        width: 78;
        height: auto;
        max-height: 85%;
        background: #1e293b;
        border: round #94a3b8;
        padding: 1 2;
    }
    #split-targets {
        height: 10;
        background: #0f172a;
        background-tint: transparent;
        border: solid #64748b;
        margin-top: 1;
    }
    #split-targets:focus {
        border: solid #38bdf8;
        background-tint: transparent;
    }
    #split-targets > ListItem {
        background: transparent;
    }
    #split-targets > ListItem.-highlight,
    #split-targets:focus > ListItem.-highlight {
        background: #1e3a5f;
    }
    ModalScreen Input {
        background: #0f172a;
        background-tint: transparent;
        border: solid #64748b;
        color: #ffffff;
    }
    ModalScreen Input:focus {
        background: #0f172a;
        background-tint: transparent;
        border: solid #38bdf8;
    }
    ModalScreen Input > .input--placeholder {
        color: #94a3b8;
        text-style: none;
    }
    .modal-title {
        text-style: bold;
        color: #ffffff;
        margin-bottom: 1;
    }
    #cwd-completions {
        height: auto;
        max-height: 4;
        padding: 0 1;
        margin-top: 0;
        background: #0f172a;
        border: solid #64748b;
        color: #cbd5e1;
        display: none;
    }
    #cwd-completions.visible {
        display: block;
    }
    #quick-chat-bar {
        height: 3;
        background: ansi_default;
        border: round #64748b;
        border-title-align: left;
        border-title-color: #cbd5e1;
        border-title-background: ansi_default;
        padding: 0 1;
        margin: 0 1;
    }
    #quick-chat-bar:focus-within {
        background: ansi_default;
        border: round #38bdf8;
        border-title-color: #7dd3fc;
        border-title-style: bold;
    }
    #quick-chat-input {
        width: 1fr;
        background: ansi_default;
        background-tint: transparent;
        color: #ffffff;
    }
    #quick-chat-input:focus {
        background: ansi_default;
        background-tint: transparent;
    }
    #quick-chat-input > .input--placeholder {
        color: #94a3b8;
        text-style: none;
    }
    #quick-chat-input > .input--cursor {
        background: #ffffff;
        color: #0f172a;
    }
    #quick-chat-input > .input--selection {
        background: #1e3a5f;
        color: #ffffff;
    }
    #confirm-bar {
        height: auto;
        min-height: 1;
        padding: 0 2;
        background: #422006;
        border-top: solid #facc15;
        color: #fefce8;
        display: none;
    }
    #confirm-bar.visible {
        display: block;
    }
    #confirm-bar.danger {
        background: #4c0519;
        border-top: solid #fb7185;
        color: #fff1f2;
    }
    #hotkey-bar {
        height: auto;
        background: ansi_default;
        padding: 0 1;
        color: #e2e8f0;
    }
    .modal-label {
        color: #e2e8f0;
        margin-top: 1;
    }
    .modal-buttons {
        height: auto;
        margin-top: 1;
        align: right middle;
    }
    .modal-buttons Button {
        margin-left: 1;
        background: #334155;
        color: #ffffff;
        border: round #94a3b8;
    }
    .modal-buttons Button:hover,
    .modal-buttons Button:focus {
        background: #475569;
        border: round #e2e8f0;
    }
    .modal-buttons Button.-primary {
        background: #0284c7;
        color: #ffffff;
        border: round #7dd3fc;
    }
    .modal-buttons Button.-primary:hover,
    .modal-buttons Button.-primary:focus {
        background: #0369a1;
        border: round #bae6fd;
    }
    """

    BINDINGS = [
        Binding("enter", "open_selected", "Open", show=True),
        Binding("space", "toggle_select", "Select", show=True),
        Binding("a", "toggle_select_all", "All", show=True),
        Binding("d", "delete_sessions", "Delete", show=True),
        Binding("delete", "delete_sessions", "Delete", show=False),
        Binding("m", "send_message", "Msg", show=True),
        Binding("c", "handover_context", "Handover", show=True),
        Binding("w", "jump_waiting", "Waiting", show=True),
        Binding("v", "split_view", "Split", show=True),
        Binding("g", "toggle_group_workspace", "Dir", show=True),
        Binding("t", "toggle_tree", "Tree", show=True),
        Binding("i", "focus_quick_chat", "Chat", show=True),
        Binding("n", "new_session", "New", show=True),
        Binding("N", "quick_new_session", "Quick New", show=False),
        Binding("k", "kill_active", "Stop Bg", show=True),
        Binding("r", "rename_selected", "Rename", show=True),
        Binding("p", "pin_selected", "Pin", show=True),
        Binding("slash", "focus_search", "Search", show=True),
        Binding("tab", "toggle_scope", "Scope", show=True, priority=True),
        Binding("left", "collapse_group", "Collapse", show=False),
        Binding("right", "expand_group", "Expand", show=False),
        Binding("l", "toggle_lang", "Lang", show=True),
        Binding("u", "check_or_update", "Update", show=True),
        Binding("q", "quit_prompt", "Quit", show=True),
        Binding("escape", "clear_search", "Clear", show=False),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.frame: int = 0
        self.scope_workspace: Optional[str] = None
        self.group_by_workspace: bool = data.get_group_by_workspace()
        self.collapsed_workspaces: set[str] = data.get_collapsed_workspaces()
        self.pinned_workspaces: set[str] = data.get_pinned_workspaces()
        self.tree_view: bool = False
        self.search_query: str = ""
        self.launch_cwd: str = tmux_ctrl.get_launch_cwd()
        self._last_signature: str = ""
        self._preview_key: str = ""
        self._active_windows: list[tmux_ctrl.TmuxSessionWindow] = []
        self._sessions: list[data.SessionInfo] = []
        self._workspace_groups: list[data.WorkspaceGroup] = []
        self.selected_ids: set[str] = set()
        self._pending_mode: Optional[str] = None  # "delete" | "kill" | "quit" | "update" | None
        self._pending_delete_targets: list[data.SessionInfo] = []
        self._pending_kill: Optional[tuple[str, str]] = None  # (window_id, pane_id)
        self._gen: int = 0  # bumped on every foreground refresh; stale poll results are dropped
        self._poll_busy: bool = False
        self._search_timer = None
        self._rebuilding_list: bool = False
        self._last_jumped_waiting_wid: Optional[str] = None
        self._version_info: version.VersionInfo = version.get_local_version_info()
        self._update_status: Optional[version.UpdateStatus] = None
        self._update_busy: bool = False

    @property
    def all_workspaces(self) -> bool:
        return self.scope_workspace is None

    @staticmethod
    def _top_hint_text() -> str:
        kind = tmux_ctrl.backend_kind()
        if kind == "windows_wt":
            return t("top_hint_win_wt")
        if kind == "windows_console":
            return t("top_hint_win_console")
        return t("top_hint")

    def _maybe_attach_inline(self) -> None:
        wid = tmux_ctrl.pop_pending_attach()
        if not wid:
            return
        try:
            with self.suspend():
                rc = tmux_ctrl.attach_inline(wid)
        except Exception as exc:
            self.notify(f"Attach failed: {exc}", severity="error", timeout=10)
            return
        if rc == -1:
            detail = ""
            try:
                import win_daemon

                detail = win_daemon.last_attach_error()
            except Exception:
                pass
            msg = f"Failed to attach terminal: {detail}" if detail else "Failed to attach terminal to background session"
            self.notify(msg, severity="error", timeout=10)
        self._refresh_data(force=True)

    def compose(self) -> ComposeResult:
        ver_bit = f" [#94a3b8]v{escape(self._version_info.version)}[/]"
        with Horizontal(id="top-bar"):
            yield Static(f"[#38bdf8]◈[/] [bold #ffffff]AGY Session Manager[/]{ver_bit}", id="brand", markup=True)
            yield Static("", id="scope-badge")
            yield Static(self._top_hint_text(), id="hint-badge")
        with Container(id="search-bar"):
            yield Input(placeholder=t("search_placeholder"), id="search-input")
        with Horizontal(id="main-body"):
            with Vertical(id="left-pane"):
                yield ListView(id="session-list")
            with Vertical(id="right-pane"):
                yield Static("", id="preview-header", markup=True)
                with VerticalScroll(id="preview-scroll"):
                    yield Static("", id="preview-body")
        with Container(id="quick-chat-bar"):
            yield QuickChatInput(
                placeholder=t("quick_chat_placeholder"),
                id="quick-chat-input",
                compact=True,
                select_on_focus=False,
            )
        yield Static("", id="confirm-bar", markup=True)
        yield Static(t("hotkey_bar"), id="hotkey-bar", markup=True)

    def on_mount(self) -> None:
        self.ansi_color = True
        tmux_ctrl.register_manager_window()
        self.query_one("#search-input", Input).can_focus = False
        self._update_quick_chat_bar()
        self._refresh_data(force=True)
        self.query_one("#session-list", ListView).focus()
        self.set_interval(0.12, self._tick_animation)
        self.set_interval(1.0, self._poll_data)
        self._start_update_check(force=False, notify_result=False)

    def _start_update_check(self, force: bool = False, notify_result: bool = False) -> None:
        if self._update_busy:
            return
        self._update_busy = True

        def _worker() -> None:
            st = version.check_for_updates(force=force)

            def _done() -> None:
                self._update_busy = False
                self._update_status = st
                self._version_info = st.local
                self._update_top_bar()
                if notify_result:
                    if st.error:
                        self.notify(t("notify_update_check_fail", err=st.error), severity="warning")
                    elif st.update_available:
                        self._show_confirm(
                            "update",
                            t("confirm_update", local=st.local.short_label(), remote=st.remote_short),
                            danger=False,
                        )
                    else:
                        self.notify(t("notify_update_up_to_date", ver=st.local.short_label()), severity="information")

            try:
                self.call_from_thread(_done)
            except Exception:
                self._update_busy = False

        self.run_worker(_worker, thread=True, group="update-check")

    def _tick_animation(self) -> None:
        if not self.is_running:
            return
        self.frame = (self.frame + 1) % 1000
        try:
            lv = self.query_one("#session-list", ListView)
        except Exception:
            return
        for item in lv.children:
            if isinstance(item, SessionListItem) and item.section_header is None:
                if (
                    (item.workspace_group is not None and (item.workspace_group.waiting_count > 0 or item.workspace_group.running_count > 0))
                    or (item.unlinked_window is not None and item.unlinked_window.waiting_for_user)
                    or (
                        item.session is not None
                        and item.session.state_kind in ("waiting", "running", "background")
                    )
                ):
                    item.render_row(self.frame)

    def _poll_data(self) -> None:
        """Periodic refresh. All tmux / SQLite / file work runs in a worker thread."""
        if self._pending_mode is not None or self._poll_busy:
            return
        self._poll_busy = True
        gen = self._gen
        scope_ws = self.scope_workspace
        query = self.search_query

        def _worker() -> None:
            launch_cwd = ""
            state = None
            try:
                launch_cwd = tmux_ctrl.get_launch_cwd()
                state = self._collect_state(scope_ws, query)
            except Exception:
                state = None
            try:
                self.call_from_thread(self._poll_done, gen, launch_cwd, state)
            except Exception:
                self._poll_busy = False

        self.run_worker(_worker, thread=True, group="poll")

    def _poll_done(self, gen: int, launch_cwd: str, state) -> None:
        self._poll_busy = False
        # A foreground refresh or a confirm prompt happened meanwhile: this snapshot is stale
        if state is None or gen != self._gen or self._pending_mode is not None:
            return
        if launch_cwd and launch_cwd != self.launch_cwd:
            self.launch_cwd = launch_cwd
            self._update_quick_chat_bar()
        windows, sessions = state
        self._apply_state(windows, sessions, force=False)

    @staticmethod
    def _autolink_windows(
        windows: list[tmux_ctrl.TmuxSessionWindow],
        sessions: list[data.SessionInfo],
    ) -> None:
        """Tag tmux panes with the conversation their agy process actually holds.

        Windows started with `n` / quick chat have no conversation ID at spawn time, and
        agy can switch conversation inside a window. The presence lock owner PID tells
        which conversation each pane is running.
        """
        holders = data.presence_lock_holders()
        if holders:
            parents = {s.conversation_id: s.parent_conversation_id for s in sessions}
            for w in windows:
                if not w.pane_pid:
                    continue
                held = [cid for cid, pid in holders.items() if data.pid_is_descendant(pid, w.pane_pid)]
                if not held or w.conv_id in held:
                    continue
                # Subagent conversations are locked by the same process; link the top-level one
                roots = [cid for cid in held if not parents.get(cid)]
                pick = roots or held
                if len(pick) == 1:
                    tmux_ctrl.link_window(w, pick[0])
            return

        # Fallback without /proc/locks (Windows): match a newly spawned unlinked window
        # to a unique newly locked root session in the same workspace.
        linked_cids = {w.conv_id for w in windows if w.conv_id}
        for w in windows:
            if w.conv_id or not w.created_at or not w.cwd:
                continue
            w_cwd = os.path.normcase(data.normalize_workspace_path(w.cwd))
            candidates = [
                s
                for s in sessions
                if s.is_externally_locked
                and s.conversation_id not in linked_cids
                and not s.parent_conversation_id
                and s.last_modified_ts >= w.created_at - 5.0
                and os.path.normcase(data.normalize_workspace_path(s.workspace_path)) == w_cwd
            ]
            if len(candidates) == 1:
                cid = candidates[0].conversation_id
                tmux_ctrl.link_window(w, cid)
                linked_cids.add(cid)

    def _collect_state(
        self, scope_workspace: Optional[str], query: str
    ) -> tuple[list[tmux_ctrl.TmuxSessionWindow], list[data.SessionInfo]]:
        """Gather tmux + AGY state. Touches no widgets, so it is safe off the UI thread."""
        windows = tmux_ctrl.list_session_windows()
        sessions = data.fetch_sessions(
            limit=200,
            workspace_filter=scope_workspace,
            search_query=query,
        )
        self._autolink_windows(windows, sessions)
        for w in windows:
            w.waiting_for_user = tmux_ctrl.detect_waiting_prompt(w.pane_id or w.window_id)
        return windows, sessions

    def _target_workspace_cwd(self, allow_missing: bool = False) -> str:
        """Resolve contextual target workspace from highlighted group/session, scope, or launch_cwd."""
        it = self._current_item()
        cand = ""
        if it is not None:
            if it.workspace_group is not None:
                cand = it.workspace_group.norm_path
            elif it.unlinked_window is not None:
                cand = it.unlinked_window.cwd
            elif it.session is not None:
                cand = it.session.workspace_path
        if cand:
            norm = data.normalize_workspace_path(cand)
            if norm and (allow_missing or Path(norm).is_dir()):
                return norm
        if self.scope_workspace:
            norm = data.normalize_workspace_path(self.scope_workspace)
            if norm and (allow_missing or Path(norm).is_dir()):
                return norm
        return self.launch_cwd

    def _update_quick_chat_bar(self) -> None:
        bar = self.query_one("#quick-chat-bar", Container)
        target_cwd = self._target_workspace_cwd(allow_missing=False)
        bar.border_title = Content(data.shorten_path(target_cwd, 60))

    def _update_top_bar(self) -> None:
        scope_el = self.query_one("#scope-badge", Static)
        active_cnt = len(self._active_windows)
        visible_ids = {s.conversation_id for s in self._sessions}
        sel_cnt = len(self.selected_ids & visible_ids)
        hidden_cnt = len(self.selected_ids) - sel_cnt
        unlinked_wait = sum(1 for w in self._active_windows if not w.conv_id and w.waiting_for_user)
        sess_wait = sum(1 for s in self._sessions if s.state_kind == "waiting")
        wait_cnt = unlinked_wait + sess_wait
        wait_part = f"  [bold #fb7185]{t('waiting_badge', n=wait_cnt)}[/]" if wait_cnt > 0 else ""
        group_part = f"  [bold #7dd3fc]{t('group_badge')}[/]" if self.group_by_workspace else ""
        tree_part = f"  [bold #d8b4fe]{t('tree_badge')}[/]" if self.tree_view else ""
        if hidden_cnt > 0:
            sel_part = f"  [bold #fb7185]{t('selected_badge_hidden', n=sel_cnt, h=hidden_cnt)}[/]"
        elif sel_cnt > 0:
            sel_part = f"  [bold #fb7185]{t('selected_badge', n=sel_cnt)}[/]"
        else:
            sel_part = ""
        active_part = f"[#cbd5e1]{t('active_count', n=active_cnt)}[/]"
        upd_part = (
            f"  [bold #facc15]{t('update_badge')}[/]"
            if (self._update_status is not None and self._update_status.update_available)
            else ""
        )
        if self.scope_workspace is None:
            scope_el.update(
                _mk(f"[bold #4ade80]{t('scope_all')}[/]  {active_part}{group_part}{tree_part}{wait_part}{sel_part}{upd_part}")
            )
        else:
            short = data.shorten_path(self.scope_workspace, 28)
            scope_el.update(
                _mk(f"[bold #7dd3fc]{escape(t('scope_ws', path=short))}[/]  {active_part}{group_part}{tree_part}{wait_part}{sel_part}{upd_part}")
            )

    def _refresh_data(self, force: bool = False, select_key: Optional[str] = None) -> None:
        """Synchronous refresh, used right after a user action so the list reflects it at once."""
        self._gen += 1
        self.pinned_workspaces = data.get_pinned_workspaces()
        windows, sessions = self._collect_state(self.scope_workspace, self.search_query)
        self._apply_state(windows, sessions, force=force, select_key=select_key)

    def _group_selection_state(self, group: data.WorkspaceGroup) -> str:
        if not group.sessions:
            return "none"
        cids = [s.conversation_id for s in group.sessions]
        sel_n = sum(1 for cid in cids if cid in self.selected_ids)
        if sel_n == 0:
            return "none"
        if sel_n == len(cids):
            return "all"
        return "partial"

    def _refresh_group_selection_markers(self) -> None:
        lv = self.query_one("#session-list", ListView)
        for child in lv.children:
            if isinstance(child, SessionListItem) and child.workspace_group is not None:
                child.set_group_sel_state(self._group_selection_state(child.workspace_group), self.frame)

    def _apply_state(
        self,
        windows: list[tmux_ctrl.TmuxSessionWindow],
        sessions: list[data.SessionInfo],
        force: bool = False,
        select_key: Optional[str] = None,
    ) -> None:
        win_by_cid = {w.conv_id: w for w in windows if w.conv_id}
        unlinked = [w for w in windows if not w.conv_id]
        if self.scope_workspace:
            norm_scope = data.normalize_workspace_path(self.scope_workspace)
            unlinked = [w for w in unlinked if data.normalize_workspace_path(w.cwd) == norm_scope]

        for s in sessions:
            w = win_by_cid.get(s.conversation_id)
            if w:
                s.tmux_window_id = w.window_id
                s.tmux_window_name = w.window_name
                s.tmux_pane_id = w.pane_id or None
                s.tmux_window_panes = w.window_panes
                if w.waiting_for_user:
                    s.waiting_for_user = True

        # Split into active (in tmux, waiting, or running) vs history
        active_sessions = [
            s for s in sessions if s.is_active_in_tmux or s.state_kind in ("waiting", "running", "background")
        ]
        history_sessions = [
            s for s in sessions if not (s.is_active_in_tmux or s.state_kind in ("waiting", "running", "background"))
        ]

        # Waiting first, then pinned, then recency
        active_sessions.sort(key=lambda s: (s.state_kind != "waiting", not s.pinned, -s.last_modified_ts))
        history_sessions.sort(key=lambda s: (not s.pinned, -s.last_modified_ts))

        self._active_windows = windows
        self._sessions = sessions
        self._update_top_bar()

        sig = repr(
            (
                [(w.window_id, w.window_name, w.conv_id, w.cwd, w.title, w.waiting_for_user) for w in unlinked],
                [
                    (
                        s.conversation_id,
                        s.display_title,
                        s.status,
                        s.not_fully_idle,
                        s.step_count,
                        s.tmux_window_id,
                        s.tmux_pane_id,
                        s.tmux_window_panes,
                        s.is_externally_locked,
                        s.waiting_for_user,
                        s.pinned,
                        s.state_kind,
                    )
                    for s in active_sessions
                ],
                [
                    (s.conversation_id, s.display_title, s.step_count, s.pinned, s.is_externally_locked, s.state_kind)
                    for s in history_sessions
                ],
                self.scope_workspace,
                self.group_by_workspace,
                tuple(sorted(self.collapsed_workspaces)),
                tuple(sorted(self.pinned_workspaces)),
                self.tree_view,
                i18n.get_lang(),
                self.search_query,
            )
        )

        if not force and sig == self._last_signature:
            return
        self._last_signature = sig

        lv = self.query_one("#session-list", ListView)
        selected_key = select_key or self._current_key()

        specs: list[dict] = []

        def _sess_spec(sess: data.SessionInfo, prefix: str = "", in_ws: bool = False) -> dict:
            return {
                "key_id": f"conv:{sess.conversation_id}",
                "session": sess,
                "selected": sess.conversation_id in self.selected_ids,
                "tree_prefix": prefix,
                "in_workspace_group": in_ws,
            }

        def _win_spec(w: tmux_ctrl.TmuxSessionWindow, in_ws: bool = False) -> dict:
            return {
                "key_id": f"win:{w.pane_id or w.window_id}",
                "unlinked_window": w,
                "in_workspace_group": in_ws,
            }

        if self.group_by_workspace:
            groups = data.group_sessions_by_workspace(
                sessions=active_sessions + history_sessions,
                unlinked_windows=unlinked,
                pinned_workspaces=self.pinned_workspaces,
                launch_cwd=self.launch_cwd,
                include_empty_pinned=(self.scope_workspace is None and not self.search_query.strip()),
            )
            self._workspace_groups = groups
            auto_expand = bool(self.search_query.strip()) or (self.scope_workspace is not None)
            for g in groups:
                is_collapsed = (g.norm_path in self.collapsed_workspaces) and not auto_expand
                specs.append(
                    {
                        "key_id": f"ws:{g.norm_path}",
                        "workspace_group": g,
                        "collapsed": is_collapsed,
                        "group_sel_state": self._group_selection_state(g),
                    }
                )
                if not is_collapsed:
                    specs.extend(_win_spec(w, in_ws=True) for w in g.unlinked_windows)
                    if self.tree_view:
                        tree_rows = data.build_session_tree(g.sessions)
                        specs.extend(_sess_spec(sess, prefix, in_ws=True) for sess, prefix in tree_rows)
                    else:
                        specs.extend(_sess_spec(sess, in_ws=True) for sess in g.sessions)
        elif self.tree_view:
            self._workspace_groups = []
            if unlinked:
                specs.append({"key_id": "__hdr_unlinked", "section_header": t("sec_live_windows", n=len(unlinked))})
                specs.extend(_win_spec(w) for w in unlinked)
            combined = active_sessions + history_sessions
            if combined:
                tree_rows = data.build_session_tree(combined)
                specs.append({"key_id": "__hdr_tree", "section_header": t("sec_tree", n=len(tree_rows))})
                specs.extend(_sess_spec(sess, prefix) for sess, prefix in tree_rows)
        else:
            self._workspace_groups = []
            total_active = len(unlinked) + len(active_sessions)
            if total_active > 0:
                specs.append({"key_id": "__hdr_active", "section_header": t("sec_active", n=total_active)})
                specs.extend(_win_spec(w) for w in unlinked)
                specs.extend(_sess_spec(sess) for sess in active_sessions)
            if history_sessions:
                specs.append({"key_id": "__hdr_history", "section_header": t("sec_history", n=len(history_sessions))})
                specs.extend(_sess_spec(sess) for sess in history_sessions)

        if not specs:
            specs.append({"key_id": "__empty", "section_header": t("empty_list")})

        # Same rows in the same order: update them in place. This is the common case while a
        # session is running (step counts tick every second) and keeps scroll position stable.
        existing = list(lv.children)
        if (
            len(existing) == len(specs)
            and all(isinstance(c, SessionListItem) for c in existing)
            and [c.key_id for c in existing] == [sp["key_id"] for sp in specs]
        ):
            for idx, (child, spec) in enumerate(zip(existing, specs)):
                child.apply_spec(spec, self.frame)
                if select_key and child.key_id == select_key and not child.disabled:
                    lv.index = idx
            self._render_preview(self._current_item())
            self._update_quick_chat_bar()
            return

        self._rebuilding_list = True
        try:
            lv.clear()
            items = [SessionListItem(**spec) for spec in specs]
            for it in items:
                lv.append(it)

            # Restore selection: keep exact key (including workspace headers), else prefer first session
            target_idx: Optional[int] = None
            if selected_key:
                for idx, it in enumerate(items):
                    if it.key_id == selected_key and not it.disabled:
                        target_idx = idx
                        break
            if target_idx is None:
                for idx, it in enumerate(items):
                    if not it.disabled and (it.session is not None or it.unlinked_window is not None):
                        target_idx = idx
                        break
            if target_idx is None:
                for idx, it in enumerate(items):
                    if not it.disabled:
                        target_idx = idx
                        break

            if target_idx is not None:
                lv.index = target_idx
                self._render_preview(items[target_idx])
            else:
                self._render_preview(None)
        finally:
            self._rebuilding_list = False
        self._update_quick_chat_bar()

    def _current_item(self) -> Optional[SessionListItem]:
        lv = self.query_one("#session-list", ListView)
        item = lv.highlighted_child
        if isinstance(item, SessionListItem) and not item.disabled:
            return item
        return None

    def _current_key(self) -> Optional[str]:
        it = self._current_item()
        return it.key_id if it else None

    @on(ListView.Highlighted, "#session-list")
    def _on_highlight(self, event: ListView.Highlighted) -> None:
        if not self._rebuilding_list and self._pending_mode is not None:
            self._clear_confirm()
        if isinstance(event.item, SessionListItem) and not event.item.disabled:
            self._render_preview(event.item)
            self._update_quick_chat_bar()

    @on(ListView.Selected, "#session-list")
    def _on_selected(self, event: ListView.Selected) -> None:
        self.action_open_selected()

    def _render_preview(self, item: Optional[SessionListItem]) -> None:
        hdr = self.query_one("#preview-header", Static)
        body = self.query_one("#preview-body", Static)

        if item is None:
            hdr.update(t("preview_none"))
            body.update("")
            return

        if item.workspace_group is not None:
            g = item.workspace_group
            name, _ = _split_workspace_label(g.norm_path)
            status_bits: list[str] = []
            if g.pinned:
                status_bits.append(t("preview_ws_pinned"))
            if g.norm_path and not g.exists:
                status_bits.append(t("preview_ws_missing"))
            status_line = ("  ".join(status_bits) + "\n") if status_bits else ""
            path_disp = g.norm_path or t("ws_no_workspace")
            summary_line = t(
                "preview_ws_summary",
                active=g.active_count,
                waiting=g.waiting_count,
                total=g.total_count,
            )
            hdr.update(
                _mk(
                    f"[bold #7dd3fc]📁 {escape(name)}[/]\n"
                    f"{status_line}"
                    f"[#94a3b8]{t('lbl_dir')}[/] [#f8fafc]{escape(path_disp)}[/]\n"
                    f"[#cbd5e1]{summary_line}[/]"
                )
            )
            out = Text()
            out.append(t("preview_ws_actions_title") + "\n", style="bold #38bdf8")
            out.append(t("preview_ws_actions_body") + "\n\n", style="#e2e8f0")
            out.append(t("preview_ws_recent_title") + "\n", style="bold #38bdf8")
            if not g.sessions and not g.unlinked_windows:
                out.append(t("preview_ws_no_sessions") + "\n", style="#94a3b8")
            else:
                for w in g.unlinked_windows[:4]:
                    w_icon = "⚠ " if getattr(w, "waiting_for_user", False) else "● "
                    out.append(w_icon, style="bold #fb7185" if getattr(w, "waiting_for_user", False) else "bold #38bdf8")
                    out.append(f"{getattr(w, 'title', '') or getattr(w, 'window_name', '')}\n", style="#f8fafc")
                for s in g.sessions[:12]:
                    kind = s.state_kind
                    if kind == "waiting":
                        ic, st = "⚠ ", "bold #fb7185"
                    elif kind in ("running", "background"):
                        ic, st = "● ", "bold #2dd4bf"
                    elif kind == "active_idle":
                        ic, st = "● ", "bold #4ade80"
                    elif kind == "external_idle":
                        ic, st = "◉ ", "bold #d8b4fe"
                    else:
                        ic, st = "○ ", "#94a3b8"
                    rel = data.format_relative_time(s.last_modified_ts)
                    out.append(ic, style=st)
                    out.append(s.display_title, style="#f8fafc")
                    if rel:
                        out.append(f"  · {rel}", style="#94a3b8")
                    out.append("\n")
            body.update(out)
            return

        if item.unlinked_window is not None:
            w = item.unlinked_window
            live_hint = t("preview_live_hint_win") if tmux_ctrl.use_windows_backend() else t("preview_live_hint")
            hdr.update(
                _mk(
                    f"[bold #7dd3fc]{escape(w.title or w.window_name)}[/]\n"
                    f"[#94a3b8]{t('lbl_window')}[/] [#f8fafc]{escape(w.window_name)}[/]  "
                    f"[#94a3b8]{t('lbl_dir')}[/] [#f8fafc]{escape(w.cwd)}[/]\n"
                    f"{live_hint}"
                )
            )
            pane_text = tmux_ctrl.capture_pane(w.pane_id or w.window_id, lines=40)
            body.update(Text(pane_text or t("preview_empty_screen"), style="#cbd5e1"))
            return

        s = item.session
        assert s is not None
        status_map = {
            "waiting": t("status_waiting"),
            "running": t("status_running"),
            "background": t("status_background"),
            "active_idle": t("status_active_idle"),
            "external_idle": t("status_external_idle"),
            "history": t("status_history"),
        }
        status_label = status_map.get(s.state_kind, s.status)
        rel = data.format_relative_time(s.last_modified_ts)

        parent_line = ""
        if s.parent_conversation_id:
            agent_bit = (
                f"  [#94a3b8]{t('lbl_agent')}[/] [#d8b4fe]{escape(s.agent_name)}[/]"
                if s.agent_name
                else ""
            )
            parent_line = f"\n[#94a3b8]{t('lbl_parent')}[/] [#f8fafc]{escape(s.parent_conversation_id[:8])}[/]{agent_bit}"

        hdr.update(
            _mk(
                f"[bold #ffffff]{escape(s.display_title)}[/]\n"
                f"{status_label}  [#cbd5e1]·  {t('steps', n=s.step_count)}  ·  {rel}[/]\n"
                f"[#94a3b8]{t('lbl_dir')}[/] [#f8fafc]{escape(s.workspace_path or '(none)')}[/]\n"
                f"[#94a3b8]{t('lbl_id')}[/]  [#cbd5e1]{escape(s.conversation_id)}[/]{parent_line}"
            )
        )

        if s.state_kind == "waiting" and s.tmux_window_id:
            pane_text = tmux_ctrl.capture_pane(s.tmux_pane_id or s.tmux_window_id, lines=40)
            if pane_text:
                body.update(Text(pane_text, style="#fb7185"))
                return

        msgs = data.load_transcript_preview(s.conversation_id, max_messages=8)
        if msgs:
            out = Text()
            for role, text in msgs:
                if role == "USER":
                    out.append(f"{t('lbl_you')}\n", style="bold #38bdf8")
                    out.append(text + "\n\n", style="#ffffff")
                else:
                    out.append("AGY\n", style="bold #4ade80")
                    out.append(text + "\n\n", style="#e2e8f0")
            body.update(out)
        elif s.tmux_window_id:
            pane_text = tmux_ctrl.capture_pane(s.tmux_pane_id or s.tmux_window_id, lines=40)
            body.update(Text(pane_text or t("preview_no_transcript"), style="#cbd5e1"))
        else:
            fallback = s.preview.strip() if s.preview else t("preview_no_preview")
            body.update(Text(fallback, style="#cbd5e1"))

    def _toggle_group_collapsed(self, norm_path: str, collapse: Optional[bool] = None) -> None:
        if collapse is None:
            if norm_path in self.collapsed_workspaces:
                self.collapsed_workspaces.remove(norm_path)
            else:
                self.collapsed_workspaces.add(norm_path)
        elif collapse:
            self.collapsed_workspaces.add(norm_path)
        else:
            self.collapsed_workspaces.discard(norm_path)
        data.set_collapsed_workspaces(self.collapsed_workspaces)
        self._refresh_data(force=True)

    def action_collapse_group(self) -> None:
        lv = self.query_one("#session-list", ListView)
        if not lv.has_focus or not self.group_by_workspace:
            return
        if self._pending_mode is not None:
            self._clear_confirm()
        it = self._current_item()
        if it is None:
            return
        if it.workspace_group is not None:
            if not it.collapsed:
                self._toggle_group_collapsed(it.workspace_group.norm_path, collapse=True)
            return
        # On a session/window inside a group: jump up to its parent workspace group header
        cur_idx = lv.index
        if cur_idx is None:
            return
        children = list(lv.children)
        for idx in range(cur_idx - 1, -1, -1):
            c = children[idx]
            if isinstance(c, SessionListItem) and c.workspace_group is not None:
                lv.index = idx
                return

    def action_expand_group(self) -> None:
        lv = self.query_one("#session-list", ListView)
        if not lv.has_focus or not self.group_by_workspace:
            return
        if self._pending_mode is not None:
            self._clear_confirm()
        it = self._current_item()
        if it is None or it.workspace_group is None:
            return
        if it.collapsed:
            self._toggle_group_collapsed(it.workspace_group.norm_path, collapse=False)
            return
        # Already expanded: step into its first child if any
        cur_idx = lv.index
        if cur_idx is None:
            return
        children = list(lv.children)
        if cur_idx + 1 < len(children):
            nxt = children[cur_idx + 1]
            if isinstance(nxt, SessionListItem) and not nxt.disabled and nxt.workspace_group is None:
                lv.index = cur_idx + 1

    def action_open_selected(self) -> None:
        if self._pending_mode is not None:
            return
        it = self._current_item()
        if it is None:
            return
        if it.workspace_group is not None:
            self._toggle_group_collapsed(it.workspace_group.norm_path)
            return
        if it.unlinked_window is not None:
            ok = tmux_ctrl.select_window(it.unlinked_window.window_id, it.unlinked_window.pane_id)
            if ok:
                self._maybe_attach_inline()
            elif tmux_ctrl.backend_kind() == "windows_wt":
                self.notify(
                    t("notify_win_already_open", title=it.unlinked_window.title or it.unlinked_window.window_name),
                    severity="information",
                )
            return
        if it.session is not None:
            s = it.session
            if s.is_externally_locked and not s.tmux_window_id:
                # Another agy process (other terminal or a background -p turn) owns this
                # conversation; opening a second one on top of it would corrupt it.
                self.notify(t("notify_open_ext", title=s.display_title), severity="warning")
                return
            if s.tmux_window_id and tmux_ctrl.backend_kind() == "windows_wt":
                if not tmux_ctrl.select_window(s.tmux_window_id, s.tmux_pane_id or ""):
                    self.notify(t("notify_win_already_open", title=s.display_title), severity="information")
                return
            cwd = s.workspace_path or self.launch_cwd
            if not s.tmux_window_id and s.workspace_path and not Path(s.workspace_path).is_dir():
                self.notify(t("notify_cwd_missing", path=s.workspace_path), severity="warning")
            ok = tmux_ctrl.open_or_resume_session(
                conversation_id=s.conversation_id,
                cwd=cwd,
                title=s.display_title,
            )
            if not ok:
                self.notify(t("notify_open_fail", title=s.display_title), severity="error")
            else:
                self._maybe_attach_inline()
                if tmux_ctrl.use_windows_backend():
                    self._refresh_data(force=True)

    def action_send_message(self) -> None:
        if self._pending_mode is not None:
            self._clear_confirm()

        targets_sessions: list[data.SessionInfo] = []
        target_unlinked: Optional[tmux_ctrl.TmuxSessionWindow] = None

        if self.selected_ids:
            by_id = {s.conversation_id: s for s in self._sessions}
            targets_sessions = [by_id[cid] for cid in self.selected_ids if cid in by_id]
            if not targets_sessions:
                self.selected_ids.clear()
                self._update_top_bar()
                return
        else:
            it = self._current_item()
            if it is None:
                return
            if it.unlinked_window is not None:
                target_unlinked = it.unlinked_window
            elif it.session is not None:
                targets_sessions = [it.session]
            else:
                return

        if target_unlinked is not None and not tmux_ctrl.supports_live_input():
            self.notify(t("notify_win_live_msg_unsupported"), severity="warning")
            return
        if (
            len(targets_sessions) == 1
            and targets_sessions[0].tmux_window_id
            and not tmux_ctrl.supports_live_input()
        ):
            self.notify(t("notify_win_live_msg_unsupported"), severity="warning")
            return

        if target_unlinked is not None:
            summary = t("msg_target_unlinked", title=target_unlinked.title or target_unlinked.window_name)
        elif len(targets_sessions) == 1:
            s = targets_sessions[0]
            mode_str = t("mode_tmux") if s.tmux_window_id else t("mode_bg")
            summary = t("msg_target_one", title=s.display_title, mode=mode_str)
        else:
            live_n = sum(1 for s in targets_sessions if s.tmux_window_id)
            bg_n = len(targets_sessions) - live_n
            summary = t("msg_target_broadcast", total=len(targets_sessions), live=live_n, bg=bg_n)

        target_cids = [s.conversation_id for s in targets_sessions]
        target_wid = (
            (target_unlinked.pane_id or target_unlinked.window_id)
            if target_unlinked is not None
            else None
        )
        was_multi = bool(self.selected_ids)

        def _after(msg: Optional[str]) -> None:
            if not msg:
                return
            # Re-resolve fresh state at send time so targets are never stale
            by_id = {s.conversation_id: s for s in self._sessions}
            resolved_sessions = [by_id[cid] for cid in target_cids if cid in by_id]
            launch_cwd = self.launch_cwd

            def _worker() -> None:
                ok_cnt = 0
                fail_cnt = 0
                skipped_ext = 0
                skipped_wait = 0
                # Never paste + Enter into a pane showing a permission prompt: the Enter
                # would answer the prompt (possibly approving it) instead of sending text.
                if target_wid is not None:
                    if tmux_ctrl.detect_waiting_prompt(target_wid):
                        skipped_wait += 1
                    elif tmux_ctrl.send_text_to_window(target_wid, msg, submit=True):
                        ok_cnt += 1
                    else:
                        fail_cnt += 1
                else:
                    for s in resolved_sessions:
                        if s.tmux_window_id:
                            pane = s.tmux_pane_id or s.tmux_window_id
                            if tmux_ctrl.detect_waiting_prompt(pane):
                                skipped_wait += 1
                                continue
                            ok = tmux_ctrl.send_text_to_window(pane, msg, submit=True)
                        elif s.is_externally_locked:
                            skipped_ext += 1
                            continue
                        else:
                            ok = tmux_ctrl.send_background_prompt(
                                s.conversation_id,
                                s.workspace_path or launch_cwd,
                                msg,
                                on_exit=self._bg_prompt_exit_cb(s.display_title),
                            )
                        if ok:
                            ok_cnt += 1
                        else:
                            fail_cnt += 1

                def _finish() -> None:
                    if was_multi and self.selected_ids:
                        self.selected_ids.clear()
                    if ok_cnt > 0 or was_multi:
                        self._refresh_data(force=True)
                    extra = t("notify_msg_partial_ext", n=skipped_ext) if skipped_ext else ""
                    if skipped_wait:
                        extra += t("notify_msg_partial_wait", n=skipped_wait)
                    if skipped_wait and not (ok_cnt or fail_cnt or skipped_ext):
                        self.notify(t("notify_msg_wait_only", n=skipped_wait), severity="warning")
                    elif skipped_ext and not (ok_cnt or fail_cnt or skipped_wait):
                        self.notify(t("notify_msg_skipped_only", n=skipped_ext), severity="warning")
                    elif fail_cnt or skipped_ext or skipped_wait:
                        self.notify(
                            t("notify_msg_partial", ok=ok_cnt, fail=fail_cnt, extra=extra),
                            severity="warning",
                        )
                    else:
                        self.notify(t("notify_msg_sent", n=ok_cnt), severity="information")

                self.call_from_thread(_finish)

            self.run_worker(_worker, thread=True)

        self.push_screen(SendMessageModal(summary), _after)

    def _bg_prompt_exit_cb(self, title: str):
        """Build an on_exit callback reporting a failed background `agy -p` turn."""

        def _cb(rc: int, log_path: str) -> None:
            if rc == 0:
                return
            self.call_from_thread(
                self.notify,
                t("notify_bg_fail", title=title, rc=rc, log=log_path or "-"),
                severity="error",
                timeout=12,
            )

        return _cb

    def action_handover_context(self) -> None:
        if self._pending_mode is not None:
            self._clear_confirm()
        it = self._current_item()
        if it is None or it.session is None:
            self.notify(t("notify_handover_need_saved"), severity="warning")
            return
        src = it.session
        targets = [s for s in self._sessions if s.conversation_id != src.conversation_id]
        if not targets:
            self.notify(t("notify_handover_no_target"), severity="warning")
            return
        targets.sort(key=lambda s: (not s.is_active_in_tmux, not s.pinned, -s.last_modified_ts))

        initial_ctx = data.build_handover_context(src, max_messages=6)

        def _after(res: Optional[tuple[str, str]]) -> None:
            if res is None:
                return
            target_cid, handover_text = res
            by_id = {s.conversation_id: s for s in self._sessions}
            tgt = by_id.get(target_cid)
            if tgt is None:
                self.notify(t("notify_handover_missing"), severity="error")
                return
            launch_cwd = self.launch_cwd

            def _worker() -> None:
                ext_skip = False
                wait_skip = False
                live_unsupported = False
                ok = False
                if tgt.tmux_window_id:
                    if not tmux_ctrl.supports_live_input():
                        live_unsupported = True
                    else:
                        pane = tgt.tmux_pane_id or tgt.tmux_window_id
                        if tmux_ctrl.detect_waiting_prompt(pane):
                            wait_skip = True
                        else:
                            ok = tmux_ctrl.send_text_to_window(pane, handover_text, submit=True)
                elif tgt.is_externally_locked:
                    ext_skip = True
                else:
                    ok = tmux_ctrl.send_background_prompt(
                        tgt.conversation_id,
                        tgt.workspace_path or launch_cwd,
                        handover_text,
                        on_exit=self._bg_prompt_exit_cb(tgt.display_title),
                    )

                def _finish() -> None:
                    if live_unsupported:
                        self.notify(t("notify_win_live_msg_unsupported"), severity="warning")
                    elif wait_skip:
                        self.notify(t("notify_handover_wait", title=tgt.display_title), severity="warning")
                    elif ext_skip:
                        self.notify(t("notify_handover_ext", title=tgt.display_title), severity="warning")
                    elif ok:
                        self._refresh_data(force=True)
                        self.notify(t("notify_handover_ok", title=tgt.display_title), severity="information")
                    else:
                        self.notify(t("notify_handover_fail", title=tgt.display_title), severity="error")

                self.call_from_thread(_finish)

            self.run_worker(_worker, thread=True)

        self.push_screen(HandoverModal(src, targets, initial_ctx), _after)

    def action_jump_waiting(self) -> None:
        if self._pending_mode is not None:
            self._clear_confirm()
        lv = self.query_one("#session-list", ListView)
        # Collect waiting entries from full state so collapsed workspace groups are also found
        waiting_live: list[tuple[str, str, str, str, str]] = []  # (key_id, window_id, pane_id, title, ws_norm)
        waiting_other: list[tuple[str, data.SessionInfo, str]] = []  # (key_id, session, ws_norm)

        unlinked_list = [w for w in self._active_windows if not w.conv_id]
        if self.scope_workspace:
            norm_scope = data.normalize_workspace_path(self.scope_workspace)
            unlinked_list = [w for w in unlinked_list if data.normalize_workspace_path(w.cwd) == norm_scope]

        for w in unlinked_list:
            if w.waiting_for_user:
                waiting_live.append(
                    (
                        f"win:{w.pane_id or w.window_id}",
                        w.window_id,
                        w.pane_id,
                        w.title or w.window_name,
                        data.normalize_workspace_path(w.cwd),
                    )
                )
        for s in self._sessions:
            if s.state_kind == "waiting":
                ws_norm = data.normalize_workspace_path(s.workspace_path)
                if s.tmux_window_id:
                    waiting_live.append(
                        (
                            f"conv:{s.conversation_id}",
                            s.tmux_window_id,
                            s.tmux_pane_id or "",
                            s.display_title,
                            ws_norm,
                        )
                    )
                else:
                    waiting_other.append((f"conv:{s.conversation_id}", s, ws_norm))

        def _focus_row(target_key: str, ws_norm: str) -> None:
            if self.group_by_workspace and ws_norm in self.collapsed_workspaces:
                self.collapsed_workspaces.discard(ws_norm)
                data.set_collapsed_workspaces(self.collapsed_workspaces)
                self._refresh_data(force=True, select_key=target_key)
                return
            for idx, child in enumerate(lv.children):
                if isinstance(child, SessionListItem) and child.key_id == target_key:
                    lv.index = idx
                    break

        if waiting_live:
            chosen = waiting_live[0]
            if len(waiting_live) > 1 and self._last_jumped_waiting_wid is not None:
                keys = [e[2] or e[1] for e in waiting_live]
                if self._last_jumped_waiting_wid in keys:
                    next_pos = (keys.index(self._last_jumped_waiting_wid) + 1) % len(waiting_live)
                    chosen = waiting_live[next_pos]
            key_id, wid, pid, title, ws_norm = chosen
            self._last_jumped_waiting_wid = pid or wid
            _focus_row(key_id, ws_norm)
            ok = tmux_ctrl.select_window(wid, pid)
            if ok:
                self._maybe_attach_inline()
            elif tmux_ctrl.backend_kind() == "windows_wt":
                self.notify(t("notify_win_already_open", title=title), severity="information")
            return

        if waiting_other:
            key_id, s, ws_norm = waiting_other[0]
            _focus_row(key_id, ws_norm)
            if s.is_externally_locked:
                self.notify(t("notify_waiting_ext", title=s.display_title), severity="warning")
            else:
                self.notify(t("notify_waiting_located", title=s.display_title), severity="information")
            return

        self.notify(t("notify_waiting_none"), severity="information")

    def _launch_split(self, first: data.SessionInfo, second: data.SessionInfo) -> None:
        for s in (first, second):
            if s.is_externally_locked and not s.tmux_window_id:
                self.notify(t("notify_split_ext", title=s.display_title), severity="warning")
                return
        ok = tmux_ctrl.open_split_view(
            (first.conversation_id, first.workspace_path or self.launch_cwd, first.display_title),
            (second.conversation_id, second.workspace_path or self.launch_cwd, second.display_title),
        )
        if self.selected_ids:
            self.selected_ids.clear()
        self._refresh_data(force=True)
        if not ok:
            self.notify(t("notify_split_fail"), severity="error")

    def action_split_view(self) -> None:
        if self._pending_mode is not None:
            self._clear_confirm()

        by_id = {s.conversation_id: s for s in self._sessions}
        if len(self.selected_ids) > 2:
            self.notify(t("notify_split_need_two", n=len(self.selected_ids)), severity="warning")
            return

        if len(self.selected_ids) == 2:
            pair = [by_id[cid] for cid in self.selected_ids if cid in by_id]
            if len(pair) == 2:
                self._launch_split(pair[0], pair[1])
                return

        if len(self.selected_ids) == 1:
            cid = next(iter(self.selected_ids))
            first = by_id.get(cid)
        else:
            it = self._current_item()
            first = it.session if it is not None else None

        if first is None:
            self.notify(t("notify_split_need_saved"), severity="warning")
            return

        candidates = [s for s in self._sessions if s.conversation_id != first.conversation_id]
        candidates.sort(key=lambda s: (not s.is_active_in_tmux, not s.pinned, -s.last_modified_ts))
        can_unsplit = first.tmux_window_panes > 1 and bool(first.tmux_pane_id)

        if not candidates and not can_unsplit:
            self.notify(t("notify_split_no_target"), severity="warning")
            return

        def _after(choice: Optional[str]) -> None:
            if not choice:
                return
            if choice == "__unsplit__":
                if first.tmux_pane_id and tmux_ctrl.unsplit_pane(first.tmux_pane_id):
                    self._refresh_data(force=True)
                    self.notify(t("notify_unsplit_ok", title=first.display_title), severity="information")
                else:
                    self.notify(t("notify_unsplit_fail"), severity="error")
                return
            fresh = {s.conversation_id: s for s in self._sessions}
            f_cur = fresh.get(first.conversation_id, first)
            s_cur = fresh.get(choice)
            if s_cur is None:
                self.notify(t("notify_target_missing"), severity="error")
                return
            self._launch_split(f_cur, s_cur)

        self.push_screen(SplitTargetModal(first, candidates, can_unsplit=can_unsplit), _after)

    def action_toggle_group_workspace(self) -> None:
        if self._pending_mode is not None:
            self._clear_confirm()
        self.group_by_workspace = not self.group_by_workspace
        data.set_group_by_workspace(self.group_by_workspace)
        self._refresh_data(force=True)
        self.notify(
            t("notify_group_on") if self.group_by_workspace else t("notify_group_off"),
            severity="information",
        )

    def action_toggle_tree(self) -> None:
        if self._pending_mode is not None:
            self._clear_confirm()
        self.tree_view = not self.tree_view
        self._refresh_data(force=True)

    def action_new_session(self) -> None:
        if self._pending_mode is not None:
            self._clear_confirm()

        default_cwd = self._target_workspace_cwd(allow_missing=False)
        known = data.list_known_workspaces(
            current_cwd=default_cwd,
            extra_paths=[self.launch_cwd],
            only_existing=True,
        )

        def _after(res: Optional[tuple[str, str]]) -> None:
            if res is None:
                return
            cwd, extra_args = res
            if not tmux_ctrl.spawn_new_session(cwd=cwd, extra_args=extra_args):
                self.notify(t("notify_quick_chat_fail"), severity="error")
            else:
                self._maybe_attach_inline()
                if tmux_ctrl.use_windows_backend():
                    self._refresh_data(force=True)

        self.push_screen(NewSessionModal(default_cwd, known_workspaces=known), _after)

    def action_quick_new_session(self) -> None:
        """Instantly launch a new session in the highlighted workspace directory (Shift+N)."""
        if self._pending_mode is not None:
            self._clear_confirm()
        it = self._current_item()
        if it is not None and it.workspace_group is not None:
            g = it.workspace_group
            if g.norm_path and not g.exists:
                self.notify(t("notify_cwd_invalid", path=g.norm_path), severity="error")
                return
        target = self._target_workspace_cwd(allow_missing=False)
        if not Path(target).is_dir():
            self.notify(t("notify_cwd_invalid", path=target), severity="error")
            return
        if not tmux_ctrl.spawn_new_session(cwd=target):
            self.notify(t("notify_quick_chat_fail"), severity="error")
        else:
            self._maybe_attach_inline()
            if tmux_ctrl.use_windows_backend():
                self._refresh_data(force=True)

    def _show_confirm(self, mode: str, message: str, danger: bool = False) -> None:
        self._pending_mode = mode
        bar = self.query_one("#confirm-bar", Static)
        bar.update(message)
        bar.add_class("visible")
        if danger:
            bar.add_class("danger")
        else:
            bar.remove_class("danger")

    def _clear_confirm(self) -> None:
        self._pending_mode = None
        self._pending_delete_targets = []
        self._pending_kill = None
        bar = self.query_one("#confirm-bar", Static)
        bar.update("")
        bar.remove_class("visible")
        bar.remove_class("danger")

    def action_kill_active(self) -> None:
        if self._pending_mode == "quit":
            self._clear_confirm()
            tmux_ctrl.kill_server()
            self.exit()
            return
        # Second 'k' confirms closing the window ('k' is also vim "up", so never act on one press)
        if self._pending_mode == "kill" and self._pending_kill is not None:
            wid, pid = self._pending_kill
            self._clear_confirm()
            tmux_ctrl.kill_window(wid, pid)
            self._refresh_data(force=True)
            return
        if self._pending_mode is not None:
            self._clear_confirm()
        it = self._current_item()
        if it is None:
            return
        wid: Optional[str] = None
        pid: str = ""
        title = ""
        if it.unlinked_window is not None:
            wid = it.unlinked_window.window_id
            pid = it.unlinked_window.pane_id
            title = it.unlinked_window.title or it.unlinked_window.window_name
        elif it.session is not None and it.session.tmux_window_id:
            wid = it.session.tmux_window_id
            pid = it.session.tmux_pane_id or ""
            title = it.session.display_title
        if wid:
            self._pending_kill = (wid, pid)
            self._show_confirm("kill", t("confirm_kill", title=escape(title)), danger=True)

    def action_rename_selected(self) -> None:
        if self._pending_mode is not None:
            self._clear_confirm()
        it = self._current_item()
        if it is None or it.session is None:
            return
        s = it.session

        def _after(new_name: Optional[str]) -> None:
            if new_name is None:
                return
            synced = data.rename_session(s.conversation_id, new_name)
            if s.tmux_window_id and new_name.strip():
                tmux_ctrl.set_window_title(s.tmux_window_id, new_name.strip(), s.tmux_pane_id or "")
            self._refresh_data(force=True)
            if synced and new_name.strip():
                if s.is_live:
                    self.notify(t("notify_renamed_live", name=new_name.strip()), severity="information")
                else:
                    self.notify(t("notify_renamed", name=new_name.strip()), severity="information")

        self.push_screen(RenameModal(s.display_title), _after)

    def action_toggle_select(self) -> None:
        if self._pending_mode is not None:
            self._clear_confirm()
        it = self._current_item()
        if it is None:
            return
        if it.workspace_group is not None:
            cids = [s.conversation_id for s in it.workspace_group.sessions]
            if not cids:
                return
            if all(cid in self.selected_ids for cid in cids):
                for cid in cids:
                    self.selected_ids.discard(cid)
            else:
                for cid in cids:
                    self.selected_ids.add(cid)
            lv = self.query_one("#session-list", ListView)
            for child in lv.children:
                if isinstance(child, SessionListItem) and child.session is not None:
                    if child.session.conversation_id in cids:
                        child.set_multi_selected(child.session.conversation_id in self.selected_ids, self.frame)
            self._refresh_group_selection_markers()
            self._update_top_bar()
            return
        if it.session is None:
            return
        cid = it.session.conversation_id
        if cid in self.selected_ids:
            self.selected_ids.remove(cid)
            it.set_multi_selected(False, self.frame)
        else:
            self.selected_ids.add(cid)
            it.set_multi_selected(True, self.frame)
        self._refresh_group_selection_markers()
        self._update_top_bar()

    def action_toggle_select_all(self) -> None:
        if self._pending_mode is not None:
            self._clear_confirm()
        if self.selected_ids:
            self.selected_ids.clear()
        else:
            for s in self._sessions:
                self.selected_ids.add(s.conversation_id)
        lv = self.query_one("#session-list", ListView)
        for child in lv.children:
            if isinstance(child, SessionListItem) and child.session is not None:
                child.set_multi_selected(
                    child.session.conversation_id in self.selected_ids,
                    self.frame,
                )
        self._refresh_group_selection_markers()
        self._update_top_bar()

    def action_delete_sessions(self) -> None:
        # Second 'd' confirms pending deletion
        if self._pending_mode == "delete" and self._pending_delete_targets:
            targets = list(self._pending_delete_targets)
            self._clear_confirm()
            killed_cids: list[str] = []
            for s in targets:
                if s.tmux_window_id:
                    tmux_ctrl.kill_window(s.tmux_window_id, s.tmux_pane_id or "")
                    killed_cids.append(s.conversation_id)
            if killed_cids:
                # Give agy a moment to exit and release its lock before removing its files
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    holders = data.presence_lock_holders()
                    if not any(data.check_presence_lock(cid, holders) for cid in killed_cids):
                        break
                    time.sleep(0.1)
            cids = [s.conversation_id for s in targets]
            deleted, failed = data.delete_sessions(cids)
            for cid in deleted:
                self.selected_ids.discard(cid)
            self._refresh_data(force=True)
            if failed:
                self.notify(
                    t("notify_deleted_partial", deleted=len(deleted), failed=len(failed), err=failed[0][1]),
                    severity="error",
                )
            else:
                msg = t("notify_deleted_one") if len(deleted) == 1 else t("notify_deleted_many", n=len(deleted))
                self.notify(msg, severity="information")
            return

        if self.selected_ids:
            by_id = {s.conversation_id: s for s in self._sessions}
            targets = [by_id[cid] for cid in self.selected_ids if cid in by_id]
            if not targets:
                self.selected_ids.clear()
                self._update_top_bar()
                return
        else:
            it = self._current_item()
            if it is None:
                return
            if it.workspace_group is not None:
                return
            if it.session is None:
                self.notify(t("notify_unsaved_delete"), severity="warning")
                return
            targets = [it.session]

        # Sessions owned by an agy process outside agym cannot be deleted safely
        external = [s for s in targets if s.is_externally_locked and not s.tmux_window_id]
        if external:
            targets = [s for s in targets if s not in external]
            self.notify(t("notify_delete_ext", n=len(external)), severity="warning")
            if not targets:
                return

        self._pending_delete_targets = targets
        has_live = any(s.is_live or s.state_kind in ("waiting", "running", "background") for s in targets)
        live_warn = t("confirm_live_warn") if has_live else ""
        if len(targets) == 1:
            title = escape(targets[0].display_title)
            msg = t("confirm_delete_one", title=title, cid=targets[0].conversation_id[:8], warn=live_warn)
        else:
            msg = t("confirm_delete_many", n=len(targets), warn=live_warn)
        self._show_confirm("delete", msg, danger=True)

    def action_pin_selected(self) -> None:
        if self._pending_mode is not None:
            self._clear_confirm()
        it = self._current_item()
        if it is None:
            return
        if it.workspace_group is not None:
            g = it.workspace_group
            if not g.norm_path:
                self.notify(t("notify_ws_no_dir_pin"), severity="warning")
                return
            is_pinned = data.toggle_pin_workspace(g.norm_path)
            name, _ = _split_workspace_label(g.norm_path)
            self._refresh_data(force=True)
            self.notify(
                t("notify_ws_pinned", name=name) if is_pinned else t("notify_ws_unpinned", name=name),
                severity="information",
            )
            return
        if it.session is None:
            return
        data.toggle_pin(it.session.conversation_id)
        self._refresh_data(force=True)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "toggle_scope" and len(self.screen_stack) > 1:
            return False
        return True

    def action_toggle_scope(self) -> None:
        if self._pending_mode is not None:
            self._clear_confirm()
        if self.scope_workspace is None:
            self.scope_workspace = self._target_workspace_cwd(allow_missing=False)
        else:
            self.scope_workspace = None
        self._refresh_data(force=True)

    def action_focus_quick_chat(self) -> None:
        if self._pending_mode is not None:
            self._clear_confirm()
        inp = self.query_one("#quick-chat-input", QuickChatInput)
        inp.focus()
        inp.cursor_position = len(inp.value)

    @on(events.DescendantFocus, "#quick-chat-bar")
    def _on_quick_chat_focus(self) -> None:
        if self._pending_mode is not None:
            self._clear_confirm()

    @on(events.Click, "#quick-chat-bar")
    def _on_quick_chat_bar_click(self) -> None:
        self.action_focus_quick_chat()

    @on(Input.Submitted, "#quick-chat-input")
    def _on_quick_chat_submit(self, event: Input.Submitted) -> None:
        prompt = event.value.strip()
        if not prompt:
            return
        inp = self.query_one("#quick-chat-input", QuickChatInput)
        inp.value = ""
        target_cwd = self._target_workspace_cwd(allow_missing=False)
        ok = tmux_ctrl.spawn_new_session(cwd=target_cwd, initial_prompt=prompt)
        if ok:
            self.query_one("#session-list", ListView).focus()
            self._maybe_attach_inline()
            self._refresh_data(force=True)
        else:
            inp.value = prompt
            inp.cursor_position = len(prompt)
            self.notify(t("notify_quick_chat_fail"), severity="error")

    def action_focus_search(self) -> None:
        if self._pending_mode is not None:
            self._clear_confirm()
        bar = self.query_one("#search-bar", Container)
        bar.add_class("visible")
        inp = self.query_one("#search-input", Input)
        inp.can_focus = True
        inp.focus()

    def action_clear_search(self) -> None:
        if self._pending_mode is not None:
            self._clear_confirm()
            return
        quick_inp = self.query_one("#quick-chat-input", QuickChatInput)
        if quick_inp.has_focus:
            self.query_one("#session-list", ListView).focus()
            return
        bar = self.query_one("#search-bar", Container)
        inp = self.query_one("#search-input", Input)
        if bar.has_class("visible"):
            if inp.value:
                inp.value = ""
                self.search_query = ""
                self._refresh_data(force=True)
            bar.remove_class("visible")
            inp.can_focus = False
            self.query_one("#session-list", ListView).focus()
            return
        if self.selected_ids:
            self.selected_ids.clear()
            lv = self.query_one("#session-list", ListView)
            for child in lv.children:
                if isinstance(child, SessionListItem) and child.session is not None:
                    child.set_multi_selected(False, self.frame)
            self._refresh_group_selection_markers()
            self._update_top_bar()

    @on(Input.Changed, "#search-input")
    def _on_search_changed(self, event: Input.Changed) -> None:
        self.search_query = event.value
        self._gen += 1  # drop any in-flight poll that used the old query
        if self._search_timer is not None:
            self._search_timer.stop()
        self._search_timer = self.set_timer(0.2, self._apply_search)

    def _apply_search(self) -> None:
        self._search_timer = None
        self._refresh_data(force=True)

    @on(Input.Submitted, "#search-input")
    def _on_search_submit(self) -> None:
        self.query_one("#session-list", ListView).focus()

    def action_check_or_update(self) -> None:
        if self._pending_mode == "update":
            self._clear_confirm()
            if self._update_busy:
                return
            self._update_busy = True
            self.notify(t("notify_update_running"), severity="information")

            def _worker() -> None:
                ok, msg, changed = version.run_update()
                new_info = version.get_local_version_info()

                def _done() -> None:
                    self._update_busy = False
                    self._version_info = new_info
                    if ok:
                        self._update_status = version.UpdateStatus(
                            local=new_info,
                            remote_commit=new_info.full_commit,
                            update_available=False,
                            checked_at=time.time(),
                        )
                        self._update_top_bar()
                        if changed:
                            self.notify(t("notify_update_ok", ver=new_info.short_label()), severity="information", timeout=10)
                        else:
                            self.notify(t("notify_update_up_to_date", ver=new_info.short_label()), severity="information")
                    else:
                        first_line = msg.splitlines()[0] if msg else "unknown error"
                        self.notify(t("notify_update_fail", err=first_line), severity="error", timeout=10)

                try:
                    self.call_from_thread(_done)
                except Exception:
                    self._update_busy = False

            self.run_worker(_worker, thread=True, group="update-run")
            return

        if self._pending_mode is not None:
            self._clear_confirm()

        if self._update_status is not None and self._update_status.update_available:
            self._show_confirm(
                "update",
                t(
                    "confirm_update",
                    local=self._update_status.local.short_label(),
                    remote=self._update_status.remote_short,
                ),
                danger=False,
            )
            return

        self.notify(t("notify_update_checking"), severity="information")
        self._start_update_check(force=True, notify_result=True)

    def action_toggle_lang(self) -> None:
        if self._pending_mode is not None:
            self._clear_confirm()
        i18n.toggle_lang(persist=True)
        self.query_one("#hint-badge", Static).update(self._top_hint_text())
        self.query_one("#hotkey-bar", Static).update(t("hotkey_bar"))
        self.query_one("#search-input", Input).placeholder = t("search_placeholder")
        self.query_one("#quick-chat-input", QuickChatInput).placeholder = t("quick_chat_placeholder")
        self._update_quick_chat_bar()
        self._refresh_data(force=True)
        self.notify(t("notify_lang_switched"), severity="information")

    def action_quit_prompt(self) -> None:
        if self._pending_mode == "quit":
            self._clear_confirm()
            if not tmux_ctrl.detach_client() and not os.environ.get("TMUX"):
                self.exit()
            return
        active_cnt = len(self._active_windows)
        self._show_confirm("quit", t("confirm_quit", n=active_cnt), danger=False)

    async def _request_quit_prompt(self) -> None:
        while len(self.screen_stack) > 1:
            await self.pop_screen()
        try:
            self.query_one("#session-list", ListView).focus()
        except Exception:
            pass
        self.action_quit_prompt()

    async def action_quit(self) -> None:
        """Override Textual's default Ctrl+Q quit so it never closes the manager tmux window."""
        await self._request_quit_prompt()

    async def action_help_quit(self) -> None:
        """Override Textual's default Ctrl+C hint so it opens the safe quit prompt."""
        await self._request_quit_prompt()


def main() -> None:
    app = AgySessionManagerApp()
    app.run()


if __name__ == "__main__":
    main()
