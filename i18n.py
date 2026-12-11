"""Lightweight English / Traditional Chinese i18n with system locale auto-detection."""

from __future__ import annotations

import ctypes
import locale
import os
import sys
from typing import Optional

SUPPORTED_LANGS = ("en", "zh")

STRINGS: dict[str, dict[str, str]] = {
    "en": {
        "top_hint": "In session: ← (empty input) or Alt+← to return",
        "top_hint_win_wt": "In session: ← (empty input) / Alt+← to return",
        "top_hint_win_console": "In session: ← (empty input) / Alt+← to return",
        "scope_all": "All Workspaces",
        "scope_ws": "Workspace: {path}",
        "active_count": "Active: {n}",
        "group_badge": "By Dir",
        "tree_badge": "Tree",
        "waiting_badge": "⚠ Waiting: {n} (w)",
        "selected_badge": "Selected: {n}",
        "search_placeholder": "Search title, workspace, or full-text content... (Esc to close)",
        "sec_active": "ACTIVE SESSIONS ({n})",
        "sec_history": "HISTORY ({n})",
        "sec_live_windows": "LIVE WINDOWS ({n})",
        "sec_tree": "SESSION TREE ({n})",
        "ws_no_workspace": "(no workspace)",
        "ws_missing_tag": "(missing)",
        "empty_list": "No sessions found. Press 'n' to start one.",
        "hotkey_bar": (
            "[bold #38bdf8]Enter[/] Open  "
            "[bold #38bdf8]Space[/] Select  "
            "[bold #38bdf8]a[/] All  "
            "[bold #fb7185]d[/] Del  "
            "[bold #38bdf8]m[/] Msg  "
            "[bold #38bdf8]c[/] Handover  "
            "[bold #fb7185]w[/] Wait  "
            "[bold #38bdf8]v[/] Split  "
            "[bold #38bdf8]g[/] Dir  "
            "[bold #38bdf8]t[/] Tree  "
            "[bold #38bdf8]i[/] Chat  "
            "[bold #38bdf8]n/N[/] New  "
            "[bold #38bdf8]k[/] Stop  "
            "[bold #38bdf8]r[/] Rename  "
            "[bold #38bdf8]p[/] Pin  "
            "[bold #38bdf8]/[/] Search  "
            "[bold #38bdf8]Tab[/] Scope  "
            "[bold #38bdf8]l[/] 中文  "
            "[bold #38bdf8]u[/] Update  "
            "[bold #facc15]q[/] Quit"
        ),
        "quick_chat_placeholder": "Message to start a new session... (Enter)",
        "notify_quick_chat_fail": "Failed to start new session",
        "modal_new_title": "New AGY Session",
        "modal_new_cwd": "Workspace directory (Tab complete, ↓ pick known dir or flags):",
        "modal_new_known_dirs": "Known / pinned workspaces (↑/↓ pick, Enter launch):",
        "modal_new_no_known_dirs": "[#94a3b8](no matching known workspaces)[/]",
        "ws_count_badge": "{n} sessions",
        "cwd_no_match": "[#94a3b8](no matching directories)[/]",
        "cwd_more_matches": "[#94a3b8]+{n} more[/]",
        "modal_new_args": "Extra agy flags (optional, e.g. --mode plan):",
        "btn_launch": "Launch",
        "btn_cancel": "Cancel",
        "btn_cancel_esc": "Cancel (Esc)",
        "btn_save": "Save",
        "btn_send": "Send",
        "modal_rename_title": "Rename Session (leave blank to reset)",
        "modal_msg_title": "Send Message to Session",
        "modal_msg_placeholder": "Type a prompt or command... (Enter to send / Esc to cancel)",
        "modal_handover_title": "Cross-Session Context Handover",
        "modal_handover_from": 'From: "{title}" ({cid})',
        "modal_handover_pick": "Select target session (↑/↓):",
        "modal_handover_edit": "Handover message (editable, Ctrl+S to send):",
        "btn_send_handover": "Send Handover (Ctrl+S)",
        "modal_split_title": "Side-by-Side Split View (v)",
        "modal_split_left": 'Left pane: "{title}" ({cid})',
        "modal_split_pick": "Select right pane session (↑/↓ + Enter):",
        "btn_open_split": "Open Split",
        "split_unsplit_opt": "[bold #facc15]⊟ Unsplit (move this session back to its own window)[/]",
        "tag_active": "[bold #4ade80](active)[/]",
        "tag_external": "[#d8b4fe](open externally)[/]",
        "tag_history": "[#94a3b8](history)[/]",
        "preview_none": "[#94a3b8]No session selected[/]",
        "preview_live_hint": "[bold #4ade80]● Live tmux session (press Enter to attach)[/]",
        "preview_empty_screen": "(empty screen)",
        "preview_no_transcript": "(no transcript yet)",
        "preview_no_preview": "(No transcript preview available)",
        "status_waiting": "[bold #fb7185]⚠ WAITING FOR PERMISSION / INPUT[/]",
        "status_running": "[bold #2dd4bf]● RUNNING[/]",
        "status_background": "[bold #facc15]◐ BACKGROUND TASK[/]",
        "status_active_idle": "[bold #4ade80]● ACTIVE (in background)[/]",
        "status_external_idle": "[bold #d8b4fe]◉ OPEN IN ANOTHER TERMINAL[/]",
        "status_history": "[#cbd5e1]○ HISTORY[/]",
        "lbl_window": "Window:",
        "lbl_dir": "Dir:",
        "lbl_id": "ID:",
        "lbl_parent": "Parent:",
        "lbl_agent": "Agent:",
        "lbl_you": "You",
        "mode_tmux": "active tmux window",
        "mode_bg": "background agy -p",
        "msg_target_unlinked": 'Target: "{title}" (active tmux window)',
        "msg_target_one": 'Target: "{title}" ({mode})',
        "msg_target_broadcast": "Broadcast to {total} sessions ({live} active tmux, {bg} background -p)",
        "notify_msg_skipped_only": "Skipped {n} session(s) open in another terminal (open inside agym first)",
        "notify_msg_partial": "Sent {ok}, failed {fail}{extra}",
        "notify_msg_partial_ext": ", skipped {n} external",
        "notify_msg_sent": "Message sent to {n} session(s)",
        "notify_handover_need_saved": "Please select a saved source session first",
        "notify_handover_no_target": "No other target sessions available for handover",
        "notify_handover_empty": "Handover message cannot be empty",
        "notify_handover_missing": "Target session no longer exists",
        "notify_handover_ext": '"{title}" is open in another terminal; open it in agym first before handover',
        "notify_handover_ok": 'Context handed over to "{title}"',
        "notify_handover_fail": 'Failed to hand over context to "{title}"',
        "notify_waiting_ext": '"{title}" is waiting for confirmation in another terminal',
        "notify_waiting_located": 'Located waiting session "{title}" (press Enter to open)',
        "notify_waiting_none": "No sessions currently waiting for confirmation",
        "notify_split_ext": '"{title}" is open in another terminal and cannot be split inside agym',
        "notify_split_fail": "Failed to open side-by-side split view",
        "notify_split_need_two": "Please select exactly 2 sessions to split (currently {n} selected)",
        "notify_split_need_saved": "Please select a saved session first",
        "notify_split_no_target": "No other sessions available for split view",
        "notify_unsplit_ok": 'Moved "{title}" back to its own window',
        "notify_unsplit_fail": "Failed to unsplit pane",
        "notify_target_missing": "Target session no longer exists",
        "notify_renamed_live": 'Renamed to "{name}" (synced to AGY; takes effect in open window after reopen)',
        "notify_renamed": 'Renamed to "{name}"',
        "notify_unsaved_delete": "Unsaved session window — press 'k' to close it.",
        "notify_deleted_partial": "Deleted {deleted}, failed {failed}: {err}",
        "notify_deleted_one": "Deleted 1 session.",
        "notify_deleted_many": "Deleted {n} sessions.",
        "confirm_live_warn": " [bold #facc15](includes active/running!)[/]",
        "confirm_delete_one": (
            '[bold #fb7185]⚠ Delete "{title}" ({cid})?[/]{warn}  '
            "[bold #fb7185]\\[d][/] Confirm  [#cbd5e1]\\[Esc] Cancel[/]"
        ),
        "confirm_delete_many": (
            "[bold #fb7185]⚠ Delete {n} selected sessions?[/]{warn}  "
            "[bold #fb7185]\\[d][/] Confirm  [#cbd5e1]\\[Esc] Cancel[/]"
        ),
        "confirm_quit": (
            "[bold #facc15]Leave AGY Session Manager (active: {n}):[/]  "
            "[bold #4ade80]\\[q][/] Detach (keep running)  "
            "[bold #fb7185]\\[k][/] Stop all & exit  "
            "[#cbd5e1]\\[Esc] Cancel[/]"
        ),
        "rel_s": "{n}s ago",
        "rel_m": "{n}m ago",
        "rel_h": "{n}h ago",
        "rel_d": "{n}d ago",
        "rel_mo": "{n}mo ago",
        "rel_y": "{n}y ago",
        "steps": "{n} steps",
        "badge_waiting": "WAITING",
        "badge_running": "running",
        "badge_bg": "bg task",
        "badge_active": "active",
        "badge_open": "open",
        "badge_split": "split",
        "badge_new_window": "(new window)",
        "selected_badge_hidden": "Selected: {n} (+{h} hidden by filter)",
        "notify_cwd_invalid": "Directory does not exist: {path}",
        "notify_cwd_missing": "Workspace {path} no longer exists; resuming from your home directory",
        "notify_open_ext": '"{title}" is in use by another agy process (other terminal or background turn); not opening a second copy',
        "notify_open_fail": 'Failed to open "{title}"',
        "notify_msg_partial_wait": ", skipped {n} waiting for confirmation",
        "notify_msg_wait_only": "Skipped {n} session(s) showing a permission prompt (answer it first; press w to jump)",
        "notify_bg_fail": 'Background turn on "{title}" failed (exit {rc}). Log: {log}',
        "notify_handover_wait": '"{title}" is showing a permission prompt; answer it before handing over',
        "notify_delete_ext": "Skipped {n} session(s) in use by another agy process (close them first)",
        "confirm_kill": (
            '[bold #fb7185]⚠ Close the window of "{title}"?[/] (conversation history is kept)  '
            "[bold #fb7185]\\[k][/] Confirm  [#cbd5e1]\\[Esc] Cancel[/]"
        ),
        "notify_lang_switched": "Language switched to English",
        "handover_prompt_footer": "Please continue assisting based on the cross-session context above:",
        "preview_ws_missing": "[bold #fb7185]⚠ Directory does not exist[/]",
        "preview_ws_pinned": "[bold #facc15]★ Pinned workspace[/]",
        "preview_ws_summary": "Active: {active}  ·  Waiting: {waiting}  ·  Total: {total}",
        "preview_ws_actions_title": "Quick Actions",
        "preview_ws_actions_body": (
            "Enter / ← / →   Expand or collapse this workspace\n"
            "N               Instantly launch a new session here\n"
            "n               Open New Session dialog pre-filled with this directory\n"
            "i               Focus bottom quick-chat to start a session here\n"
            "p               Pin / unpin this workspace\n"
            "Space           Select / deselect all sessions in this workspace\n"
            "Tab             Filter to this workspace / show all"
        ),
        "preview_ws_recent_title": "Sessions in this workspace",
        "preview_ws_no_sessions": "(No sessions in this workspace yet — press N, n, or i to start one)",
        "notify_ws_pinned": 'Pinned workspace "{name}"',
        "notify_ws_unpinned": 'Unpinned workspace "{name}"',
        "notify_ws_no_dir_pin": "Cannot pin the (no workspace) group",
        "notify_group_on": "Grouped by workspace directory",
        "notify_group_off": "Switched to flat list view",
        "preview_live_hint_win": "[bold #4ade80]● Live Windows session (press Enter to attach)[/]",
        "notify_win_already_open": '"{title}" is already open in a Windows Terminal tab (switch with Ctrl+Tab)',
        "notify_win_live_msg_unsupported": "Live window messaging requires tmux; close the window or send to history sessions via agy -p",
        "update_badge": "↑ Update (u)",
        "confirm_update": (
            "[bold #facc15]↑ Update available ({local} → {remote}):[/]  "
            "[bold #4ade80]\\[u][/] Update now  [#cbd5e1]\\[Esc] Cancel[/]"
        ),
        "notify_update_checking": "Checking for updates...",
        "notify_update_running": "Updating AGY Session Manager...",
        "notify_update_up_to_date": "Already up to date ({ver})",
        "notify_update_check_fail": "Update check failed: {err}",
        "notify_update_ok": "Updated to {ver}! Restart agym to apply.",
        "notify_update_fail": "Update failed: {err}",
    },
    "zh": {
        "top_hint": "Session 內：空白輸入按 ← 或 Alt+← 返回",
        "top_hint_win_wt": "Session 內：空白輸入按 ← 或 Alt+← 返回",
        "top_hint_win_console": "Session 內：空白輸入按 ← 或 Alt+← 返回",
        "scope_all": "全部 Workspace",
        "scope_ws": "工作目錄：{path}",
        "active_count": "執行中：{n}",
        "group_badge": "目錄分組",
        "tree_badge": "樹狀",
        "waiting_badge": "⚠ 待權限：{n} (w)",
        "selected_badge": "已選：{n}",
        "search_placeholder": "搜尋標題、目錄或對話全文... (Esc 關閉)",
        "sec_active": "執行中 SESSIONS ({n})",
        "sec_history": "歷史紀錄 ({n})",
        "sec_live_windows": "即時視窗 ({n})",
        "sec_tree": "SESSION 樹狀檢視 ({n})",
        "ws_no_workspace": "（無工作目錄）",
        "ws_missing_tag": "（目錄不存在）",
        "empty_list": "找不到任何 session，按 'n' 開啟新對話。",
        "hotkey_bar": (
            "[bold #38bdf8]Enter[/] 開啟  "
            "[bold #38bdf8]Space[/] 多選  "
            "[bold #38bdf8]a[/] 全選  "
            "[bold #fb7185]d[/] 刪除  "
            "[bold #38bdf8]m[/] 傳訊  "
            "[bold #38bdf8]c[/] 轉交  "
            "[bold #fb7185]w[/] 跳權限  "
            "[bold #38bdf8]v[/] 並排  "
            "[bold #38bdf8]g[/] 分組  "
            "[bold #38bdf8]t[/] 樹狀  "
            "[bold #38bdf8]i[/] 對話  "
            "[bold #38bdf8]n/N[/] 新增  "
            "[bold #38bdf8]k[/] 關閉背景  "
            "[bold #38bdf8]r[/] 改名  "
            "[bold #38bdf8]p[/] 釘選  "
            "[bold #38bdf8]/[/] 搜尋  "
            "[bold #38bdf8]Tab[/] 範圍  "
            "[bold #38bdf8]l[/] EN  "
            "[bold #38bdf8]u[/] 更新  "
            "[bold #facc15]q[/] 離開"
        ),
        "quick_chat_placeholder": "輸入訊息，按 Enter 開啟新對話...",
        "notify_quick_chat_fail": "開啟新對話失敗",
        "modal_new_title": "新增 AGY Session",
        "modal_new_cwd": "Workspace 目錄（Tab 自動補全，↓ 選取常用目錄或參數）：",
        "modal_new_known_dirs": "常用 / 最近工作目錄（↑/↓ 選擇，Enter 啟動）：",
        "modal_new_no_known_dirs": "[#94a3b8]（無符合的已知工作目錄）[/]",
        "ws_count_badge": "{n} 個",
        "cwd_no_match": "[#94a3b8]（找不到符合的目錄）[/]",
        "cwd_more_matches": "[#94a3b8]另有 {n} 項[/]",
        "modal_new_args": "額外 agy 參數（選填，例如 --mode plan）：",
        "btn_launch": "啟動",
        "btn_cancel": "取消",
        "btn_cancel_esc": "取消 (Esc)",
        "btn_save": "儲存",
        "btn_send": "送出",
        "modal_rename_title": "重新命名 Session（留空以重設）",
        "modal_msg_title": "傳送訊息給 Session",
        "modal_msg_placeholder": "輸入要傳送的指令或訊息... (Enter 送出 / Esc 取消)",
        "modal_handover_title": "跨 Session 上下文轉交",
        "modal_handover_from": '來源："{title}" ({cid})',
        "modal_handover_pick": "選擇目標 session (↑/↓)：",
        "modal_handover_edit": "轉交內容（可編輯，Ctrl+S 送出）：",
        "btn_send_handover": "送出轉交 (Ctrl+S)",
        "modal_split_title": "雙視窗並排監看 (v)",
        "modal_split_left": '左側視窗："{title}" ({cid})',
        "modal_split_pick": "選擇右側視窗 session (↑/↓ + Enter)：",
        "btn_open_split": "開啟並排",
        "split_unsplit_opt": "[bold #facc15]⊟ 取消並排（將此 session 拆回獨立視窗）[/]",
        "tag_active": "[bold #4ade80](執行中)[/]",
        "tag_external": "[#d8b4fe](外部開啟)[/]",
        "tag_history": "[#94a3b8](歷史)[/]",
        "preview_none": "[#94a3b8]尚未選取 session[/]",
        "preview_live_hint": "[bold #4ade80]● 即時 tmux session（按 Enter 切換進入）[/]",
        "preview_empty_screen": "(空白畫面)",
        "preview_no_transcript": "(尚無對話紀錄)",
        "preview_no_preview": "(無可用預覽內容)",
        "status_waiting": "[bold #fb7185]⚠ 等待權限確認 / 輸入[/]",
        "status_running": "[bold #2dd4bf]● 執行中 (RUNNING)[/]",
        "status_background": "[bold #facc15]◐ 背景任務執行中[/]",
        "status_active_idle": "[bold #4ade80]● 背景待命中 (ACTIVE)[/]",
        "status_external_idle": "[bold #d8b4fe]◉ 於其他終端開啟中[/]",
        "status_history": "[#cbd5e1]○ 歷史紀錄[/]",
        "lbl_window": "視窗：",
        "lbl_dir": "目錄：",
        "lbl_id": "ID：",
        "lbl_parent": "父對話：",
        "lbl_agent": "代理：",
        "lbl_you": "你",
        "mode_tmux": "背景執行視窗",
        "mode_bg": "背景 agy -p",
        "msg_target_unlinked": '目標："{title}"（背景執行視窗）',
        "msg_target_one": '目標："{title}"（{mode}）',
        "msg_target_broadcast": "廣播至 {total} 個 sessions（{live} 個執行中視窗、{bg} 個背景 -p）",
        "notify_msg_skipped_only": "略過 {n} 個在其他終端開啟中的 session（請先在 agym 內開啟）",
        "notify_msg_partial": "已送出 {ok} 個，失敗 {fail} 個{extra}",
        "notify_msg_partial_ext": "，略過外部開啟 {n} 個",
        "notify_msg_sent": "已送出訊息給 {n} 個 session",
        "notify_handover_need_saved": "請先選取一個已儲存的來源 session",
        "notify_handover_no_target": "目前沒有其他可轉交的目標 session",
        "notify_handover_empty": "轉交內容不可為空",
        "notify_handover_missing": "目標 session 已不存在",
        "notify_handover_ext": '"{title}" 正在其他終端開啟中，請先在 agym 內開啟後再轉交',
        "notify_handover_ok": '已將上下文轉交給 "{title}"',
        "notify_handover_fail": '轉交給 "{title}" 失敗',
        "notify_waiting_ext": '"{title}" 正在其他終端等待確認',
        "notify_waiting_located": '已定位到等待確認的 "{title}"（按 Enter 開啟）',
        "notify_waiting_none": "目前沒有等待權限確認的 session",
        "notify_split_ext": '"{title}" 正在其他終端開啟中，無法在 agym 內並排',
        "notify_split_fail": "開啟並排視窗失敗",
        "notify_split_need_two": "請剛好選取 2 個 session 進行並排（目前選取 {n} 個）",
        "notify_split_need_saved": "請先選取一個已儲存的 session",
        "notify_split_no_target": "目前沒有其他可並排的 session",
        "notify_unsplit_ok": '已將 "{title}" 拆回獨立視窗',
        "notify_unsplit_fail": "取消並排失敗",
        "notify_target_missing": "目標 session 已不存在",
        "notify_renamed_live": '已更名為 "{name}"（已同步至 AGY；開啟中的視窗重開後生效）',
        "notify_renamed": '已更名為 "{name}"',
        "notify_unsaved_delete": "尚未存檔的 session 視窗 — 請按 'k' 關閉。",
        "notify_deleted_partial": "已刪除 {deleted} 個，失敗 {failed} 個：{err}",
        "notify_deleted_one": "已刪除 1 個 session。",
        "notify_deleted_many": "已刪除 {n} 個 sessions。",
        "confirm_live_warn": " [bold #facc15]（包含執行中項目！）[/]",
        "confirm_delete_one": (
            '[bold #fb7185]⚠ 確定刪除 "{title}" ({cid})？[/]{warn}  '
            "[bold #fb7185]\\[d][/] 確認刪除  [#cbd5e1]\\[Esc] 取消[/]"
        ),
        "confirm_delete_many": (
            "[bold #fb7185]⚠ 確定刪除已選的 {n} 個 sessions？[/]{warn}  "
            "[bold #fb7185]\\[d][/] 確認刪除  [#cbd5e1]\\[Esc] 取消[/]"
        ),
        "confirm_quit": (
            "[bold #facc15]離開 AGY Session Manager（背景執行中：{n}）：[/]  "
            "[bold #4ade80]\\[q][/] 保持背景執行 (detach)  "
            "[bold #fb7185]\\[k][/] 全部關閉並離開  "
            "[#cbd5e1]\\[Esc] 取消[/]"
        ),
        "rel_s": "{n} 秒前",
        "rel_m": "{n} 分鐘前",
        "rel_h": "{n} 小時前",
        "rel_d": "{n} 天前",
        "rel_mo": "{n} 個月前",
        "rel_y": "{n} 年前",
        "steps": "{n} 步",
        "badge_waiting": "待確認",
        "badge_running": "執行中",
        "badge_bg": "背景任務",
        "badge_active": "待命",
        "badge_open": "外部開啟",
        "badge_split": "並排",
        "badge_new_window": "（新視窗）",
        "selected_badge_hidden": "已選：{n}（另有 {h} 個被篩選隱藏）",
        "notify_cwd_invalid": "目錄不存在：{path}",
        "notify_cwd_missing": "Workspace {path} 已不存在，改從家目錄恢復",
        "notify_open_ext": '"{title}" 正被另一個 agy 行程使用（其他終端或背景執行中），不重複開啟',
        "notify_open_fail": '開啟 "{title}" 失敗',
        "notify_msg_partial_wait": "，略過等待確認中 {n} 個",
        "notify_msg_wait_only": "略過 {n} 個正在顯示權限提示的 session（請先處理，按 w 跳轉）",
        "notify_bg_fail": '"{title}" 的背景執行失敗（exit {rc}）。紀錄：{log}',
        "notify_handover_wait": '"{title}" 正在顯示權限提示，請先處理後再轉交',
        "notify_delete_ext": "略過 {n} 個正被其他 agy 行程使用的 session（請先關閉）",
        "confirm_kill": (
            '[bold #fb7185]⚠ 確定關閉 "{title}" 的視窗？[/]（保留對話紀錄）  '
            "[bold #fb7185]\\[k][/] 確認關閉  [#cbd5e1]\\[Esc] 取消[/]"
        ),
        "notify_lang_switched": "已切換語言為繁體中文",
        "handover_prompt_footer": "請根據以上來自另一個 session 的上下文繼續協助：",
        "preview_ws_missing": "[bold #fb7185]⚠ 目錄已不存在[/]",
        "preview_ws_pinned": "[bold #facc15]★ 已釘選工作目錄[/]",
        "preview_ws_summary": "執行中：{active}  ·  待確認：{waiting}  ·  共 {total} 個",
        "preview_ws_actions_title": "快速操作",
        "preview_ws_actions_body": (
            "Enter / ← / →   展開或折疊此工作目錄\n"
            "N               直接在此目錄一鍵開啟新 session\n"
            "n               開啟新增視窗（自動帶入此目錄與額外參數）\n"
            "i               聚焦底部快速對話列，直接在此目錄開始新對話\n"
            "p               釘選 / 取消釘選此工作目錄\n"
            "Space           全選 / 取消選取此目錄下的所有 session\n"
            "Tab             僅顯示此工作目錄 / 顯示全部"
        ),
        "preview_ws_recent_title": "此目錄的 Sessions",
        "preview_ws_no_sessions": "（此目錄尚無 session — 按 N、n 或 i 即可快速開啟）",
        "notify_ws_pinned": '已釘選工作目錄 "{name}"',
        "notify_ws_unpinned": '已取消釘選工作目錄 "{name}"',
        "notify_ws_no_dir_pin": "無法釘選「無工作目錄」群組",
        "notify_group_on": "已切換為工作目錄分組檢視",
        "notify_group_off": "已切換為一般列表檢視",
        "preview_live_hint_win": "[bold #4ade80]● Windows 執行中 session（按 Enter 切換進入）[/]",
        "notify_win_already_open": '"{title}" 已在 Windows Terminal 分頁中開啟（請按 Ctrl+Tab 切換）',
        "notify_win_live_msg_unsupported": "對開啟中的互動視窗直接傳訊需要 tmux；請先關閉該視窗或對歷史 session 使用背景 agy -p 傳訊",
        "update_badge": "↑ 有新版本 (u)",
        "confirm_update": (
            "[bold #facc15]↑ 發現新版本（{local} → {remote}）：[/]  "
            "[bold #4ade80]\\[u][/] 立即更新  [#cbd5e1]\\[Esc] 取消[/]"
        ),
        "notify_update_checking": "正在檢查更新...",
        "notify_update_running": "正在更新 AGY Session Manager...",
        "notify_update_up_to_date": "目前已是最新版本（{ver}）",
        "notify_update_check_fail": "檢查更新失敗：{err}",
        "notify_update_ok": "已更新至 {ver}！請重新啟動 agym 套用新版。",
        "notify_update_fail": "更新失敗：{err}",
    },
}

_current_lang: Optional[str] = None


def _normalize_lang(raw: str) -> Optional[str]:
    val = (raw or "").strip().lower()
    if not val:
        return None
    if val.startswith("zh"):
        return "zh"
    if val.startswith("en"):
        return "en"
    return None


def detect_system_lang() -> str:
    """Detect language from AGYM_LANG env var, saved meta preference, or system locale."""
    env_override = _normalize_lang(os.environ.get("AGYM_LANG", ""))
    if env_override:
        return env_override

    try:
        import data

        saved = _normalize_lang(str(data.load_meta().get("lang", "")))
        if saved:
            return saved
    except Exception:
        pass

    for var in ("LC_ALL", "LC_MESSAGES", "LANG"):
        val = os.environ.get(var, "").strip().lower()
        if not val or val in ("c", "posix"):
            continue
        if val.startswith("zh"):
            return "zh"
        return "en"

    if sys.platform == "win32":
        try:
            lang_id = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            # Primary language ID 0x04 = LANG_CHINESE (zh-TW=0x0404, zh-CN=0x0804, zh-HK=0x0C04, ...)
            if (int(lang_id) & 0x3FF) == 0x04:
                return "zh"
            if lang_id:
                return "en"
        except Exception:
            pass

    try:
        loc = locale.getlocale()[0] or ""
        if loc.lower().startswith(("zh", "chinese")):
            return "zh"
    except Exception:
        pass

    return "en"


def get_lang() -> str:
    global _current_lang
    if _current_lang is None:
        _current_lang = detect_system_lang()
    return _current_lang


def set_lang(lang: str, persist: bool = True) -> str:
    global _current_lang
    norm = _normalize_lang(lang) or "en"
    _current_lang = norm
    if persist:
        try:
            import data

            meta = data.load_meta()
            meta["lang"] = norm
            data.save_meta(meta)
        except Exception:
            pass
    return norm


def toggle_lang(persist: bool = True) -> str:
    return set_lang("en" if get_lang() == "zh" else "zh", persist=persist)


def reset_cached_lang() -> None:
    """Clear cached language (useful for tests)."""
    global _current_lang
    _current_lang = None


def t(key: str, **kwargs: object) -> str:
    lang = get_lang()
    table = STRINGS.get(lang, STRINGS["en"])
    template = table.get(key) or STRINGS["en"].get(key, key)
    if kwargs:
        return template.format(**kwargs)
    return template
