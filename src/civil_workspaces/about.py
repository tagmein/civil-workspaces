"""Shared detailed About Civil Workspaces modal and live environment diagnostics."""

from __future__ import annotations

import os
import sys
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, Gtk

from . import DBUS_IFACE, DBUS_NAME, DBUS_PATH, EXTENSION_UUID, __version__
from .cli import DaemonClient
from .manager import default_workspaces_root


def _repo_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))


def _dbus_owner_status() -> str:
    try:
        proxy = Gio.DBusProxy.new_for_bus_sync(
            Gio.BusType.SESSION,
            Gio.DBusProxyFlags.DO_NOT_AUTO_START,
            None,
            DBUS_NAME,
            DBUS_PATH,
            DBUS_IFACE,
            None,
        )
        owner = proxy.get_name_owner()
        return f"online ({owner})" if owner else "offline"
    except Exception:
        return "unavailable"


def build_about_metadata(workspaces_root: str | None = None) -> dict[str, Any]:
    """Build pure-Python About metadata & live diagnostics (safe without a display server)."""
    ws_root = os.path.abspath(os.path.expanduser(workspaces_root or default_workspaces_root()))
    workspaces: list[dict[str, Any]] = []
    ws_error: str | None = None
    try:
        def_root = os.path.abspath(default_workspaces_root())
        client = DaemonClient(
            workspaces_root=None if ws_root == def_root else ws_root,
            prefer_dbus=(ws_root == def_root),
        )
        workspaces = client.list_workspaces()
    except Exception as exc:
        ws_error = str(exc)

    mounted_count = sum(1 for ws in workspaces if ws.get("mounted"))
    total_objects = sum(int(ws.get("object_count", 0)) for ws in workspaces)
    total_mounts = sum(int(ws.get("mount_count", 0)) for ws in workspaces)
    total_conflicts = sum(int(ws.get("conflict_count", 0)) for ws in workspaces)

    try:
        gtk_ver = f"{Gtk.get_major_version()}.{Gtk.get_minor_version()}.{Gtk.get_micro_version()}"
    except Exception:
        gtk_ver = "unknown"
    try:
        adw_ver = f"{Adw.get_major_version()}.{Adw.get_minor_version()}.{Adw.get_micro_version()}"
    except Exception:
        adw_ver = "unknown"

    diag_lines = [
        f"Civil Workspaces : {__version__}",
        f"Python           : {sys.version.split()[0]}",
        f"GTK / Libadwaita : {gtk_ver} / {adw_ver}",
        f"D-Bus Service    : {DBUS_NAME} ({_dbus_owner_status()})",
        f"GNOME Extension  : {EXTENSION_UUID}",
        f"Workspaces Root  : {ws_root}",
        f"Workspaces       : {len(workspaces)} total ({mounted_count} mounted)",
        f"Tracked State    : {total_objects} objects · {total_mounts} host mounts · {total_conflicts} conflicts",
    ]
    if ws_error:
        diag_lines.append(f"Workspace Query  : error ({ws_error})")
    elif workspaces:
        diag_lines.append("")
        diag_lines.append("Named Workspaces:")
        for ws in workspaces:
            if not ws.get("initialized", True):
                st = "uninitialized"
            elif ws.get("mounted"):
                st = "mounted"
            else:
                st = "unmounted"
            diag_lines.append(
                f"  - {ws.get('name')} [{st}]: {ws.get('object_count', 0)} objects, "
                f"{ws.get('mount_count', 0)} mounts, {ws.get('conflict_count', 0)} conflicts"
            )

    spec_path = os.path.join(_repo_root(), "SPEC.md")
    release_notes = (
        "<p>Pure-file Linux FUSE3 workspace ontology &amp; GTK4 application runtime.</p>"
        "<ul>"
        "<li>Independent per-workspace FUSE3 overmounts under <code>~/Workspaces/&lt;name&gt;</code> with zero SQLite.</li>"
        "<li>24 validated scalar types, parameterized composites, streamed OS <code>file</code> objects, and co-moving <code>.cws.dict</code> sidecars.</li>"
        "<li>Live bidirectional host-folder mounts (<code>System/Mounts/</code>) with external <code>inotify</code> sync &amp; conflict resolution.</li>"
        "<li>Pure-data <code>Civil Launcher</code> (<code>.chain</code>/<code>.block</code>/<code>rules.dict</code>) &amp; one-click <code>.cwapp</code> GNOME Files bundles.</li>"
        "<li>GTK4/Libadwaita Workspace Inspector, Nautilus extension, and GNOME Shell 51 Top Bar integration.</li>"
        "</ul>"
    )

    return {
        "application_name": "Civil Workspaces",
        "application_icon": "civil-workspaces",
        "developer_name": "Tag Me In",
        "version": __version__,
        "comments": (
            "User-space FUSE3 workspace ontology and pure-data GTK4 runtime. "
            "Every object keeps a stable UUID, authoritative Civil type, optional bidirectional host mount, "
            "and relationship graph stored strictly inside System/ in literal Civil files."
        ),
        "website": "https://github.com/tagmein/civil-workspaces",
        "issue_url": "https://github.com/tagmein/civil-workspaces/issues",
        "copyright": "© 2026 Tag Me In",
        "release_notes_version": __version__,
        "release_notes": release_notes,
        "credit_sections": [
            (
                "Created By",
                [
                    "Tag Me In https://github.com/tagmein",
                ],
            ),
            (
                "UI & Desktop Stack",
                [
                    "GTK 4 https://www.gtk.org",
                    "Libadwaita https://gnome.pages.gitlab.gnome.org/libadwaita/",
                    "Cairo 2D Graphics & pycairo https://www.cairographics.org",
                    "GLib, GIO & Pango https://docs.gtk.org/glib/",
                    "GNOME Shell & GJS https://gitlab.gnome.org/GNOME/gnome-shell",
                    "GNOME Files (Nautilus) & nautilus-python https://gitlab.gnome.org/GNOME/nautilus-python",
                ],
            ),
            (
                "Runtime & Python Libraries",
                [
                    "Python https://www.python.org",
                    "PyGObject & GObject Introspection https://pygobject.gnome.org",
                    "pyinotify https://github.com/seb-m/pyinotify",
                    "Setuptools https://setuptools.pypa.io",
                ],
            ),
            (
                "Filesystem & Linux Platform",
                [
                    "Linux Kernel FUSE (/dev/fuse) & inotify https://www.kernel.org",
                    "libfuse (fusermount3) https://github.com/libfuse/libfuse",
                    "D-Bus https://www.freedesktop.org/wiki/Software/dbus/",
                    "systemd https://systemd.io",
                    "freedesktop.org Shared MIME-info & XDG Specs https://www.freedesktop.org",
                ],
            ),
        ],
        "links": [
            ("Repository", "https://github.com/tagmein/civil-workspaces"),
            ("Specification (SPEC.md)", Gio.File.new_for_path(spec_path).get_uri()),
        ],
        "debug_info": "\n".join(diag_lines),
        "debug_info_filename": "civil-workspaces-diagnostics.txt",
    }


def _register_repo_icons() -> None:
    display = Gdk.Display.get_default()
    if display is None:
        return
    icons_dir = os.path.join(_repo_root(), "assets", "icons")
    if os.path.isdir(icons_dir):
        theme = Gtk.IconTheme.get_for_display(display)
        if icons_dir not in (theme.get_search_path() or []):
            theme.add_search_path(icons_dir)


def _populate_about_widget(widget: Any, meta: dict[str, Any]) -> None:
    widget.set_application_name(meta["application_name"])
    widget.set_application_icon(meta["application_icon"])
    widget.set_developer_name(meta["developer_name"])
    widget.set_version(meta["version"])
    widget.set_comments(meta["comments"])
    widget.set_website(meta["website"])
    widget.set_issue_url(meta["issue_url"])
    widget.set_copyright(meta["copyright"])
    widget.set_license_type(Gtk.License.MIT_X11)
    widget.set_release_notes_version(meta["release_notes_version"])
    widget.set_release_notes(meta["release_notes"])
    widget.set_debug_info(meta["debug_info"])
    widget.set_debug_info_filename(meta["debug_info_filename"])
    for section_title, entries in meta["credit_sections"]:
        widget.add_credit_section(section_title, entries)
    for link_title, link_url in meta["links"]:
        widget.add_link(link_title, link_url)


def present_about_dialog(parent: Gtk.Window, workspaces_root: str | None = None) -> Adw.AboutDialog:
    """Present a detailed Libadwaita About modal transient for `parent`."""
    _register_repo_icons()
    meta = build_about_metadata(workspaces_root=workspaces_root)
    dialog = Adw.AboutDialog()
    _populate_about_widget(dialog, meta)
    dialog.present(parent)
    return dialog


def create_about_window(app: Adw.Application, workspaces_root: str | None = None) -> Adw.AboutWindow:
    """Create a standalone About Civil Workspaces window for desktop/Top Bar invocations."""
    _register_repo_icons()
    meta = build_about_metadata(workspaces_root=workspaces_root)
    win = Adw.AboutWindow(application=app)
    _populate_about_widget(win, meta)
    return win
