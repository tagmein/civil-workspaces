"""GTK4 + Libadwaita Typed-Value Inspector and Multi-Workspace Manager (`civil-workspace-inspector`)."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import zipfile
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk

from . import DBUS_IFACE, DBUS_NAME, DBUS_PATH
from .about import create_about_window, present_about_dialog
from .cli import DaemonClient, _repo_root, open_in_files
from .types import (
    ALL_BASE_TYPES,
    SIDECAR_SUFFIX,
    TypedValueError,
    format_bounds_hint,
    is_sidecar_filename,
    parse_bool_text,
    sidecar_path_for,
    validate_and_normalize,
)

INLINE_EDIT_MAX_BYTES = 2 * 1024 * 1024  # 2 MiB


def _format_size(num_bytes: int) -> str:
    val = float(num_bytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if val < 1024.0 or unit == "TiB":
            return f"{int(val)} {unit}" if unit == "B" else f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{num_bytes} B"


class InspectorWindow(Adw.ApplicationWindow):
    def __init__(
        self,
        app: Adw.Application,
        client: DaemonClient,
        target_path: str | None = None,
        show_new_dialog: bool = False,
    ) -> None:
        super().__init__(application=app, title="Civil Workspaces")
        self.client = client
        self.target_path = os.path.abspath(os.path.expanduser(target_path)) if target_path else None
        self.set_default_size(680, 540)

        self.toast_overlay = Adw.ToastOverlay()
        self.set_content(self.toast_overlay)

        self.toolbar_view = Adw.ToolbarView()
        self.toast_overlay.set_child(self.toolbar_view)

        self.header = Adw.HeaderBar()
        self.toolbar_view.add_top_bar(self.header)

        self.stack = Gtk.Stack()
        self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.toolbar_view.set_content(self.stack)

        self._root_monitor: Gio.FileMonitor | None = None
        self._refresh_timeout_id: int | None = None
        self._dbus_conn: Gio.DBusConnection | None = None
        self._dbus_sub_id: int | None = None

        self._build_dashboard_page()
        self._build_inspector_page()
        self._start_watching_root()
        self.connect("close-request", self._on_close_request)

        if self.target_path:
            self.load_file(self.target_path)
            self.stack.set_visible_child_name("inspector")
        else:
            self.refresh_dashboard()
            self.stack.set_visible_child_name("dashboard")
            if show_new_dialog:
                GLib.idle_add(self._open_new_workspace_dialog)

    def _start_watching_root(self) -> None:
        """Watch ~/Workspaces for top-level directory changes and D-Bus daemon signals."""
        try:
            os.makedirs(self.client.workspaces_root, exist_ok=True)
            gfile = Gio.File.new_for_path(self.client.workspaces_root)
            self._root_monitor = gfile.monitor_directory(
                Gio.FileMonitorFlags.WATCH_MOVES, None
            )
            self._root_monitor.connect("changed", self._on_root_dir_changed)
        except Exception:
            self._root_monitor = None

        try:
            self._dbus_conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            self._dbus_sub_id = self._dbus_conn.signal_subscribe(
                DBUS_NAME,
                DBUS_IFACE,
                "WorkspacesChanged",
                DBUS_PATH,
                None,
                Gio.DBusSignalFlags.NONE,
                self._on_dbus_workspaces_changed,
            )
        except Exception:
            self._dbus_conn = None
            self._dbus_sub_id = None

    def _on_root_dir_changed(
        self,
        _monitor: Gio.FileMonitor,
        _file: Gio.File,
        _other_file: Gio.File | None,
        event_type: Gio.FileMonitorEvent,
    ) -> None:
        if event_type in (
            Gio.FileMonitorEvent.CREATED,
            Gio.FileMonitorEvent.DELETED,
            Gio.FileMonitorEvent.MOVED_IN,
            Gio.FileMonitorEvent.MOVED_OUT,
            Gio.FileMonitorEvent.RENAMED,
            Gio.FileMonitorEvent.CHANGES_DONE_HINT,
        ):
            self._schedule_dashboard_refresh(delay_ms=150)

    def _on_dbus_workspaces_changed(self, *_args: Any) -> None:
        self._schedule_dashboard_refresh(delay_ms=50)

    def _schedule_dashboard_refresh(self, delay_ms: int = 150) -> None:
        if self._refresh_timeout_id is not None:
            GLib.source_remove(self._refresh_timeout_id)
        self._refresh_timeout_id = GLib.timeout_add(delay_ms, self._run_scheduled_refresh)

    def _run_scheduled_refresh(self) -> bool:
        self._refresh_timeout_id = None
        if self.stack.get_visible_child_name() == "dashboard":
            self.refresh_dashboard()
        return GLib.SOURCE_REMOVE

    def _on_close_request(self, _win: Gtk.Window) -> bool:
        if self._refresh_timeout_id is not None:
            GLib.source_remove(self._refresh_timeout_id)
            self._refresh_timeout_id = None
        if self._root_monitor is not None:
            self._root_monitor.cancel()
            self._root_monitor = None
        if self._dbus_conn is not None and self._dbus_sub_id is not None:
            try:
                self._dbus_conn.signal_unsubscribe(self._dbus_sub_id)
            except Exception:
                pass
            self._dbus_sub_id = None
        return False

    def _toast(self, msg: str) -> None:
        self.toast_overlay.add_toast(Adw.Toast.new(msg))

    def _make_menu_button(self, label_text: str, callback: Any) -> Gtk.Button:
        btn = Gtk.Button()
        btn.add_css_class("flat")
        btn.set_child(Gtk.Label(label=label_text, xalign=0.0))
        btn.connect("clicked", callback)
        return btn

    def _build_menu_popover(self) -> Gtk.Popover:
        pop = Gtk.Popover()
        pop.set_has_arrow(True)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(6)
        box.set_margin_end(6)

        def _new_ws(_b: Gtk.Button) -> None:
            pop.popdown()
            self._open_new_workspace_dialog()

        def _open_root(_b: Gtk.Button) -> None:
            pop.popdown()
            open_in_files(self.client.workspaces_root)

        def _open_launcher(_b: Gtk.Button) -> None:
            pop.popdown()
            try:
                subprocess.Popen([os.path.join(_repo_root(), "bin", "civil-launcher")])
            except OSError as exc:
                self._toast(f"Could not launch Civil Launcher: {exc}")

        def _show_about(_b: Gtk.Button) -> None:
            pop.popdown()
            present_about_dialog(self, workspaces_root=self.client.workspaces_root)

        box.append(self._make_menu_button("New Workspace…", _new_ws))
        box.append(self._make_menu_button("Open ~/Workspaces in Files", _open_root))
        box.append(self._make_menu_button("Civil Launcher…", _open_launcher))

        sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        sep.set_margin_top(4)
        sep.set_margin_bottom(4)
        box.append(sep)
        box.append(self._make_menu_button("About Civil Workspaces…", _show_about))

        pop.set_child(box)
        return pop

    # ------------------------------------------------------------------
    # Multi-Workspace Manager Dashboard Page
    # ------------------------------------------------------------------

    def _build_dashboard_page(self) -> None:
        self._new_btn = Gtk.Button.new_from_icon_name("list-add-symbolic")
        self._new_btn.set_tooltip_text("New Workspace")
        self._new_btn.connect("clicked", lambda *_: self._open_new_workspace_dialog())
        self.header.pack_start(self._new_btn)

        self._refresh_btn = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        self._refresh_btn.set_tooltip_text("Refresh Workspaces")
        self._refresh_btn.connect("clicked", lambda *_: self.refresh_dashboard())
        self.header.pack_start(self._refresh_btn)

        self._menu_btn = Gtk.MenuButton(icon_name="open-menu-symbolic")
        self._menu_btn.set_tooltip_text("Menu")
        self._menu_popover = self._build_menu_popover()
        self._menu_btn.set_popover(self._menu_popover)
        self.header.pack_end(self._menu_btn)

        self._open_root_btn = Gtk.Button(label="Open ~/Workspaces")
        self._open_root_btn.connect("clicked", lambda *_: open_in_files(self.client.workspaces_root))
        self.header.pack_end(self._open_root_btn)

        self._back_btn = Gtk.Button.new_from_icon_name("go-previous-symbolic")
        self._back_btn.set_tooltip_text("Back to Workspaces")
        self._back_btn.set_visible(False)
        self._back_btn.connect("clicked", lambda *_: self._show_dashboard())
        self.header.pack_start(self._back_btn)

        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        clamp = Adw.Clamp()
        clamp.set_maximum_size(640)
        clamp.set_margin_top(18)
        clamp.set_margin_bottom(18)
        clamp.set_margin_start(16)
        clamp.set_margin_end(16)
        scroll.set_child(clamp)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        clamp.set_child(box)

        self.ws_group = Adw.PreferencesGroup()
        self.ws_group.set_title("Named Workspaces")
        self.ws_group.set_description(f"Root directory: {self.client.workspaces_root}")
        box.append(self.ws_group)

        self._ws_rows: list[Gtk.Widget] = []
        self.stack.add_named(scroll, "dashboard")

    def _show_dashboard(self) -> None:
        self._back_btn.set_visible(False)
        self._new_btn.set_visible(True)
        self._refresh_btn.set_visible(True)
        self.set_title("Civil Workspaces")
        self.refresh_dashboard()
        self.stack.set_visible_child_name("dashboard")

    def refresh_dashboard(self) -> None:
        for row in self._ws_rows:
            self.ws_group.remove(row)
        self._ws_rows.clear()

        try:
            workspaces = self.client.list_workspaces()
        except Exception as exc:
            self._toast(f"Failed to load workspaces: {exc}")
            workspaces = []

        if not workspaces:
            empty_row = Adw.ActionRow(
                title="No workspaces yet",
                subtitle="Click + to create a named workspace (or mkdir ~/Workspaces/<name>)",
            )
            empty_row.set_use_markup(False)
            self.ws_group.add(empty_row)
            self._ws_rows.append(empty_row)
            return

        for ws in workspaces:
            initialized = bool(ws.get("initialized", True))
            mounted = bool(ws.get("mounted"))
            conflicts = int(ws.get("conflict_count", 0))
            if not initialized:
                subtitle = (
                    "Empty folder — not yet initialized"
                    if ws.get("is_empty")
                    else "Existing folder — not yet a Civil workspace"
                )
            else:
                subtitle = (
                    f"{'Mounted' if mounted else 'Unmounted'} · "
                    f"{ws.get('object_count', 0)} objects · {ws.get('mount_count', 0)} mounts"
                )
                if conflicts:
                    subtitle += f" · {conflicts} conflict(s)"

            row = Adw.ActionRow(title=ws["name"], subtitle=subtitle)
            row.set_use_markup(False)

            if not initialized:
                init_btn = Gtk.Button(label="Initialize")
                init_btn.set_valign(Gtk.Align.CENTER)
                init_btn.add_css_class("suggested-action")
                init_btn.connect("clicked", self._on_init_workspace, ws["name"])
                row.add_suffix(init_btn)

                open_btn = Gtk.Button(label="Open in Files")
                open_btn.set_valign(Gtk.Align.CENTER)
                open_btn.connect("clicked", lambda _b, p=ws["path"]: open_in_files(p))
                row.add_suffix(open_btn)
            else:
                open_btn = Gtk.Button(label="Open in Files")
                open_btn.set_valign(Gtk.Align.CENTER)
                open_btn.add_css_class("suggested-action")
                open_btn.connect("clicked", self._on_open_workspace, ws["name"], ws["path"], mounted)
                row.add_suffix(open_btn)

                sys_btn = Gtk.Button.new_from_icon_name("emblem-system-symbolic")
                sys_btn.set_valign(Gtk.Align.CENTER)
                sys_btn.set_tooltip_text("Open System folder in Files")
                sys_btn.connect(
                    "clicked",
                    self._on_open_workspace,
                    ws["name"],
                    os.path.join(ws["path"], "System"),
                    mounted,
                )
                row.add_suffix(sys_btn)

                toggle_btn = Gtk.Button(label="Unmount" if mounted else "Mount")
                toggle_btn.set_valign(Gtk.Align.CENTER)
                toggle_btn.connect("clicked", self._on_toggle_mount, ws["name"], mounted)
                row.add_suffix(toggle_btn)

            self.ws_group.add(row)
            self._ws_rows.append(row)

    def _on_init_workspace(self, _btn: Gtk.Button, name: str) -> None:
        try:
            self.client.create_workspace(name, adopt_non_empty=True)
            self._toast(f"Initialized workspace '{name}'")
        except Exception as exc:
            self._toast(f"Initialize failed: {exc}")
        self.refresh_dashboard()

    def _on_open_workspace(self, _btn: Gtk.Button, name: str, path: str, mounted: bool) -> None:
        if not mounted:
            try:
                self.client.mount_workspace(name)
            except Exception as exc:
                self._toast(f"Could not mount {name}: {exc}")
        open_in_files(path)
        self.refresh_dashboard()

    def _on_toggle_mount(self, _btn: Gtk.Button, name: str, mounted: bool) -> None:
        try:
            if mounted:
                self.client.unmount_workspace(name)
                self._toast(f"Unmounted {name}")
            else:
                self.client.mount_workspace(name)
                self._toast(f"Mounted {name}")
        except Exception as exc:
            self._toast(str(exc))
        self.refresh_dashboard()

    def _open_new_workspace_dialog(self) -> bool:
        dialog = Adw.AlertDialog(
            heading="New Civil Workspace",
            body=f"Create a named workspace inside {self.client.workspaces_root}",
        )
        entry = Gtk.Entry()
        entry.set_placeholder_text("e.g. home, office, ford-escape-maintenance")
        dialog.set_extra_child(entry)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("create", "Create & Open")
        dialog.set_response_appearance("create", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("create")

        def on_response(_dlg: Adw.AlertDialog, response: str) -> None:
            if response != "create":
                return
            name = entry.get_text().strip()
            if not name:
                self._toast("Workspace name cannot be empty")
                return
            try:
                res = self.client.create_workspace(name)
                self._toast(f"Created workspace '{name}'")
                self.refresh_dashboard()
                open_in_files(res["path"])
            except Exception as exc:
                self._toast(f"Create failed: {exc}")

        dialog.connect("response", on_response)
        dialog.present(self)
        return False

    # ------------------------------------------------------------------
    # Typed-Value Inspector & Editor Page
    # ------------------------------------------------------------------

    def _build_inspector_page(self) -> None:
        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        clamp = Adw.Clamp()
        clamp.set_maximum_size(640)
        clamp.set_margin_top(16)
        clamp.set_margin_bottom(16)
        clamp.set_margin_start(16)
        clamp.set_margin_end(16)
        scroll.set_child(clamp)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        clamp.set_child(box)

        self.conflict_banner = Adw.Banner()
        self.conflict_banner.set_button_label("Keep Source")
        self.conflict_banner.set_revealed(False)
        self.conflict_banner.connect("button-clicked", self._on_resolve_keep_source)
        box.append(self.conflict_banner)

        self.meta_group = Adw.PreferencesGroup(title="Object Identity & Metadata")
        box.append(self.meta_group)
        self.row_workspace = Adw.ActionRow(title="Workspace")
        self.row_vpath = Adw.ActionRow(title="Virtual Path")
        self.row_oid = Adw.ActionRow(title="Stable Object ID")
        self.row_type = Adw.ActionRow(title="Authoritative Type")
        self.row_source = Adw.ActionRow(title="Backing Source")
        for r in (self.row_workspace, self.row_vpath, self.row_oid, self.row_type, self.row_source):
            r.set_use_markup(False)
            self.meta_group.add(r)

        self.editor_group = Adw.PreferencesGroup(title="Typed Value Editor")
        box.append(self.editor_group)

        self.bool_switch = Adw.SwitchRow(title="Boolean Value")
        self.bool_switch.set_visible(False)
        self.editor_group.add(self.bool_switch)

        self.text_view = Gtk.TextView()
        self.text_view.set_monospace(True)
        self.text_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.text_view.get_buffer().connect("changed", self._on_editor_changed)
        self.text_scroll = Gtk.ScrolledWindow()
        self.text_scroll.set_min_content_height(240)
        self.text_scroll.set_max_content_height(420)
        self.text_scroll.set_propagate_natural_height(True)
        self.text_scroll.set_child(self.text_view)
        self.text_frame = Gtk.Frame()
        self.text_frame.set_child(self.text_scroll)
        box.append(self.text_frame)

        self.validation_label = Gtk.Label(xalign=0.0)
        self.validation_label.set_wrap(True)
        box.append(self.validation_label)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.save_btn = Gtk.Button(label="Save Value")
        self.save_btn.add_css_class("suggested-action")
        self.save_btn.connect("clicked", self._on_save_clicked)
        btn_row.append(self.save_btn)

        self.open_app_btn = Gtk.Button(label="Open in Default App")
        self.open_app_btn.connect("clicked", self._on_open_default_app)
        btn_row.append(self.open_app_btn)

        self.convert_btn = Gtk.Button(label="Convert Type…")
        self.convert_btn.connect("clicked", self._on_convert_clicked)
        btn_row.append(self.convert_btn)
        box.append(btn_row)

        # Opt-in Custom Metadata Sidecar (<name>.cws.dict)
        self.sidecar_group = Adw.PreferencesGroup(title="Custom Metadata Sidecar (.cws.dict)")
        box.append(self.sidecar_group)
        self.sidecar_row = Adw.ActionRow(title="Sidecar File")
        self.sidecar_row.set_use_markup(False)
        self.sidecar_group.add(self.sidecar_row)

        self.sidecar_text_view = Gtk.TextView()
        self.sidecar_text_view.set_monospace(True)
        self.sidecar_text_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.sidecar_text_view.get_buffer().connect("changed", self._on_sidecar_changed)
        sc_scroll = Gtk.ScrolledWindow()
        sc_scroll.set_min_content_height(110)
        sc_scroll.set_max_content_height(220)
        sc_scroll.set_propagate_natural_height(True)
        sc_scroll.set_child(self.sidecar_text_view)
        self.sidecar_frame = Gtk.Frame()
        self.sidecar_frame.set_child(sc_scroll)
        box.append(self.sidecar_frame)

        sc_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.save_sidecar_btn = Gtk.Button(label="Save Metadata (.cws.dict)")
        self.save_sidecar_btn.connect("clicked", self._on_save_sidecar_clicked)
        sc_bar.append(self.save_sidecar_btn)
        self.sidecar_status_label = Gtk.Label(xalign=0.0)
        sc_bar.append(self.sidecar_status_label)
        self.sidecar_bar = sc_bar
        box.append(sc_bar)

        self.rel_group = Adw.PreferencesGroup(title="Relationships")
        box.append(self.rel_group)
        self._rel_rows: list[Gtk.Widget] = []

        self._current_info: dict[str, Any] | None = None
        self._inline_editable: bool = True
        self._inline_block_reason: str | None = None
        self.stack.add_named(scroll, "inspector")

    def _read_inline_content(self, path: str, info: dict[str, Any]) -> tuple[str | None, bool, str | None]:
        """Read up to INLINE_EDIT_MAX_BYTES directly from disk without D-Bus truncation."""
        if info.get("kind") in ("dir", "virtual_dir") or os.path.isdir(path):
            return None, False, "Directory object — click Open in Files below to browse"
        size = int(info.get("size", 0))
        tname = info.get("type_name")
        if tname == "cwapp" and os.path.isfile(path) and zipfile.is_zipfile(path):
            try:
                with zipfile.ZipFile(path, "r") as zf:
                    infos = zf.infolist()
                file_infos = [i for i in infos if not i.is_dir() and not i.filename.endswith("/")]
                uncompressed_total = sum(i.file_size for i in file_infos)
                lines = [
                    f"Packed Civil Application Bundle (.cwapp ZIP)",
                    f"Archive Size    : {_format_size(size)}",
                    f"Uncompressed    : {_format_size(uncompressed_total)}",
                    f"Contained Files : {len(file_infos)}",
                    "",
                    "Contents:",
                ]
                for item in file_infos[:200]:
                    lines.append(f"  {item.filename} ({_format_size(item.file_size)})")
                if len(file_infos) > 200:
                    lines.append("  …")
                return (
                    "\n".join(lines),
                    False,
                    "Packed .cwapp ZIP bundle (read-only archive view — click Launch App to run or unpack to edit files)",
                )
            except (OSError, zipfile.BadZipFile):
                return (
                    None,
                    False,
                    f"Packed .cwapp archive ({_format_size(size)}) — unreadable ZIP contents",
                )
        if tname == "bytes":
            return None, False, f"Binary .bytes payload ({_format_size(size)}) — open in default app"
        if size > INLINE_EDIT_MAX_BYTES:
            return (
                None,
                False,
                f"Large file ({_format_size(size)}, exceeds {_format_size(INLINE_EDIT_MAX_BYTES)} inline limit) — use Open in Default App",
            )
        try:
            with open(path, "rb") as fh:
                raw = fh.read(INLINE_EDIT_MAX_BYTES + 1)
        except OSError:
            fallback = info.get("content") or ""
            truncated = bool(info.get("content_truncated"))
            if truncated:
                return fallback, False, "Preview truncated — read-only"
            return fallback, not bool(info.get("is_readonly")), None

        if len(raw) > INLINE_EDIT_MAX_BYTES:
            return (
                None,
                False,
                f"Large file (> {_format_size(INLINE_EDIT_MAX_BYTES)}) — use Open in Default App",
            )
        if b"\x00" in raw:
            return None, False, f"Binary file ({_format_size(size)}) — use Open in Default App"
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None, False, f"Non-UTF-8 binary file ({_format_size(size)}) — use Open in Default App"
        if info.get("is_readonly"):
            return text, False, "Read-only file (inspecting complete contents)"
        return text, True, None

    def load_file(self, path: str) -> None:
        self.target_path = os.path.abspath(path)
        self._back_btn.set_visible(True)
        self._new_btn.set_visible(False)
        self._refresh_btn.set_visible(False)
        try:
            info = self.client.inspect_path(self.target_path)
        except Exception as exc:
            self._toast(f"Inspect failed: {exc}")
            return
        self._current_info = info
        self.set_title(f"{os.path.basename(self.target_path)} — Civil Inspector")
        self.row_workspace.set_subtitle(info["workspace"])
        self.row_vpath.set_subtitle(info["virtual_path"])
        self.row_oid.set_subtitle(info["object_id"])
        tname = info.get("type_name")
        size_str = _format_size(int(info.get("size", 0)))
        if tname == "file":
            mime = info.get("mime_type") or "application/octet-stream"
            self.row_type.set_subtitle(f"file ({mime} · {size_str})")
        elif tname:
            self.row_type.set_subtitle(f".{tname} ({format_bounds_hint(tname)} · {size_str})")
        else:
            self.row_type.set_subtitle(f"(untyped · {size_str})")
        self.row_source.set_subtitle(info.get("source_real_path") or "Workspace-owned literal file")

        conflict = info.get("conflict")
        if conflict:
            self.conflict_banner.set_title(f"Conflict: {conflict.get('reason', '')}")
            self.conflict_banner.set_revealed(True)
        else:
            self.conflict_banner.set_revealed(False)

        content, editable, block_reason = self._read_inline_content(self.target_path, info)
        self._inline_editable = editable
        self._inline_block_reason = block_reason

        if tname == "bool" and content is not None:
            self.bool_switch.set_visible(True)
            self.bool_switch.set_sensitive(editable)
            try:
                is_true = parse_bool_text(content)
            except TypedValueError:
                is_true = False
            self.bool_switch.set_active(is_true)
            self.text_frame.set_visible(False)
        elif content is None:
            self.bool_switch.set_visible(False)
            self.text_frame.set_visible(False)
        else:
            self.bool_switch.set_visible(False)
            self.text_frame.set_visible(True)
            self.text_view.set_editable(editable)
            self.text_view.get_buffer().set_text(content)

        # Opt-in sidecar panel (available for non-system regular files that aren't themselves .cws.dict)
        is_sys = info["virtual_path"] == "/System" or info["virtual_path"].startswith("/System/")
        is_dir_obj = info.get("kind") in ("dir", "virtual_dir") or os.path.isdir(self.target_path)
        is_packed_bundle = (
            tname == "cwapp"
            and os.path.isfile(self.target_path)
            and zipfile.is_zipfile(self.target_path)
        )
        self.convert_btn.set_sensitive(not (is_dir_obj or is_packed_bundle or bool(info.get("is_readonly"))))
        self.open_app_btn.set_label(
            "Launch App" if tname == "cwapp" else ("Open in Files" if is_dir_obj else "Open in Default App")
        )
        show_sidecar = not is_sys and not is_dir_obj and not is_sidecar_filename(os.path.basename(self.target_path))
        self.sidecar_group.set_visible(show_sidecar)
        self.sidecar_frame.set_visible(show_sidecar)
        self.sidecar_bar.set_visible(show_sidecar)
        if show_sidecar:
            sc_vpath = info.get("sidecar_path") or sidecar_path_for(info["virtual_path"])
            exists_sc = bool(info.get("sidecar_path"))
            self.sidecar_row.set_subtitle(
                sc_vpath if exists_sc else f"{sc_vpath} (not created yet — save below to attach)"
            )
            sc_text = info.get("sidecar_content")
            if sc_text is None:
                sc_host = f"{self.target_path}{SIDECAR_SUFFIX}"
                if os.path.isfile(sc_host):
                    try:
                        with open(sc_host, "r", encoding="utf-8") as fh:
                            sc_text = fh.read()
                    except OSError:
                        sc_text = "{}\n"
                else:
                    sc_text = "{\n}\n"
            self.sidecar_text_view.get_buffer().set_text(sc_text)
            self._on_sidecar_changed(self.sidecar_text_view.get_buffer())

        for r in self._rel_rows:
            self.rel_group.remove(r)
        self._rel_rows.clear()
        rels = info.get("relationships", [])
        if not rels:
            r = Adw.ActionRow(title="No relationships")
            r.set_use_markup(False)
            self.rel_group.add(r)
            self._rel_rows.append(r)
        else:
            for rel in rels:
                resolved = rel.get("resolved")
                sub = f"{resolved['workspace']}:{resolved['virtual_path']}" if resolved else rel["target_ref"]
                r = Adw.ActionRow(title=rel["predicate"], subtitle=sub)
                r.set_use_markup(False)
                if resolved and resolved.get("host_path"):
                    jump_btn = Gtk.Button(label="Inspect Target")
                    jump_btn.set_valign(Gtk.Align.CENTER)
                    jump_btn.connect("clicked", lambda _b, p=resolved["host_path"]: self.load_file(p))
                    r.add_suffix(jump_btn)
                self.rel_group.add(r)
                self._rel_rows.append(r)
        self._on_editor_changed(self.text_view.get_buffer())

    def _current_editor_bytes(self) -> bytes:
        info = self._current_info or {}
        if info.get("type_name") == "bool":
            return b"1" if self.bool_switch.get_active() else b"0"
        buf = self.text_view.get_buffer()
        text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)
        return text.encode("utf-8")

    def _on_editor_changed(self, _buf: Gtk.TextBuffer) -> None:
        info = self._current_info
        if not self._inline_editable:
            self.validation_label.set_text(self._inline_block_reason or "Read-only")
            self.save_btn.set_sensitive(False)
            return
        if not info or not info.get("type_name") or info.get("type_name") == "file":
            self.validation_label.set_text("OS file (streamed, ready to save)")
            self.save_btn.set_sensitive(True)
            return
        try:
            validate_and_normalize(info["type_name"], self._current_editor_bytes())
            self.validation_label.set_text(f"Valid .{info['type_name']} value")
            self.save_btn.set_sensitive(True)
        except TypedValueError as exc:
            self.validation_label.set_text(f"Invalid: {exc}")
            self.save_btn.set_sensitive(False)

    def _on_open_default_app(self, _btn: Gtk.Button) -> None:
        if not self.target_path:
            return
        if (self._current_info or {}).get("type_name") == "cwapp":
            try:
                subprocess.Popen([os.path.join(_repo_root(), "bin", "civil-launcher"), self.target_path])
            except OSError as exc:
                self._toast(f"Could not launch app: {exc}")
            return
        open_in_files(self.target_path)

    def _on_sidecar_changed(self, buf: Gtk.TextBuffer) -> None:
        text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)
        try:
            validate_and_normalize("dict", text.encode("utf-8"))
            self.sidecar_status_label.set_text("Valid .cws.dict metadata")
            self.save_sidecar_btn.set_sensitive(True)
        except TypedValueError as exc:
            self.sidecar_status_label.set_text(f"Invalid .dict: {exc}")
            self.save_sidecar_btn.set_sensitive(False)

    def _on_save_sidecar_clicked(self, _btn: Gtk.Button) -> None:
        if not self.target_path:
            return
        sc_host = f"{self.target_path}{SIDECAR_SUFFIX}"
        buf = self.sidecar_text_view.get_buffer()
        text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)
        try:
            res = validate_and_normalize("dict", text.encode("utf-8"))
            with open(sc_host, "wb") as fh:
                fh.write(res.canonical_bytes)
            self._toast(f"Saved {os.path.basename(sc_host)}")
            self.load_file(self.target_path)
        except (OSError, TypedValueError) as exc:
            self._toast(f"Sidecar save failed: {exc}")

    def _on_save_clicked(self, _btn: Gtk.Button) -> None:
        if not self.target_path:
            return
        try:
            data = self._current_editor_bytes()
            with open(self.target_path, "wb") as fh:
                fh.write(data)
            self._toast("Saved value")
            self.load_file(self.target_path)
        except OSError as exc:
            self._toast(f"Save rejected: {exc}")

    def _on_convert_clicked(self, _btn: Gtk.Button) -> None:
        if not self.target_path:
            return
        dialog = Adw.AlertDialog(
            heading="Explicit Type Conversion",
            body="Select a target Civil type (e.g. i64, f64, dec, str, list<i32>):",
        )
        entry = Gtk.Entry()
        entry.set_placeholder_text("f64")
        dialog.set_extra_child(entry)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("convert", "Convert")
        dialog.set_response_appearance("convert", Adw.ResponseAppearance.SUGGESTED)

        def on_resp(_d: Adw.AlertDialog, resp: str) -> None:
            if resp != "convert":
                return
            t = entry.get_text().strip()
            if not t:
                return
            try:
                res = self.client.convert_path(self.target_path, t, rename_suffix=True)
                new_host = os.path.join(
                    self.client.workspaces_root,
                    res["workspace"],
                    res["virtual_path"].lstrip("/"),
                )
                self._toast(f"Converted to .{res['type_name']}")
                self.load_file(new_host)
            except Exception as exc:
                self._toast(f"Conversion failed: {exc}")

        dialog.connect("response", on_resp)
        dialog.present(self)

    def _on_resolve_keep_source(self, _banner: Adw.Banner) -> None:
        info = self._current_info
        if not info or not info.get("conflict_id"):
            return
        try:
            self.client.resolve_conflict(info["workspace"], info["conflict_id"], "keep_source")
            self._toast("Conflict resolved (kept source)")
            if self.target_path:
                self.load_file(self.target_path)
        except Exception as exc:
            self._toast(f"Resolve failed: {exc}")


class CivilInspectorApp(Adw.Application):
    def __init__(
        self,
        target_path: str | None = None,
        new_workspace: bool = False,
        root: str | None = None,
        about_only: bool = False,
    ) -> None:
        super().__init__(
            application_id="in.tagme.civil.inspector",
            flags=Gio.ApplicationFlags.NON_UNIQUE,
        )
        self.target_path = target_path
        self.new_workspace = new_workspace
        self.about_only = about_only
        self.client = DaemonClient(workspaces_root=root)

    def do_activate(self) -> None:
        if self.about_only:
            win = create_about_window(self, workspaces_root=self.client.workspaces_root)
            win.present()
            return
        win = InspectorWindow(
            self,
            self.client,
            target_path=self.target_path,
            show_new_dialog=self.new_workspace,
        )
        win.present()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Civil Workspaces GTK4/Libadwaita Inspector")
    parser.add_argument("path", nargs="?", default=None, help="Path to typed file inside ~/Workspaces/<name>")
    parser.add_argument("--new-workspace", action="store_true", help="Open New Workspace dialog immediately")
    parser.add_argument("--about", action="store_true", help="Open About Civil Workspaces modal")
    parser.add_argument("--root", default=None, help="Override ~/Workspaces root")
    args = parser.parse_args(argv)
    app = CivilInspectorApp(
        target_path=args.path,
        new_workspace=args.new_workspace,
        root=args.root,
        about_only=args.about,
    )
    return app.run([])


if __name__ == "__main__":
    raise SystemExit(main())
