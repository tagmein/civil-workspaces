"""Nautilus (GNOME Files) Python extension for ~/Workspaces/** and .cwapp apps.

Installed into ~/.local/share/nautilus-python/extensions/ by `cws install-desktop`.
Activates automatically when `nautilus-python` is installed (`sudo dnf install nautilus-python`).

NOTE: Nautilus loads extensions in an embedded Python interpreter where the repo's `src/`
is not on `sys.path`. Keep this file strictly self-contained using Python stdlib and `gi.repository`.

Provides:
- Background right-click inside ~/Workspaces/<workspace>/** -> "New Civil Value" submenu
  and "Open Folder in Civil Launcher" for runnable Civil app folders.
- File/folder right-click -> "Open in Civil Launcher", "Pack into .cwapp…" (Confirm Pack modal),
  "Unpack .cwapp" (extracting packed ZIP .cwapp into a side-by-side folder and resetting stub),
  "Create Unpacked .cwapp Launcher", "Open App Folder in Files" / "Open External Folder in Files",
  and "Inspect in Civil Workspaces".
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import subprocess
import uuid
from urllib.parse import unquote, urlparse

from gi.repository import Gio, GObject, Nautilus

WORKSPACES_ROOT = os.path.realpath(
    os.path.expanduser(os.environ.get("CIVIL_WORKSPACES_ROOT", "~/Workspaces"))
)
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_WS_URI_RE = re.compile(r"^ws://([^/]+)/([^/\s]+)$")

TYPE_GROUPS: list[tuple[str, list[tuple[str, str, bytes]]]] = [
    (
        "Common",
        [
            ("Boolean (.bool)", "value.bool", b"0"),
            ("String (.str)", "value.str", b""),
            ("Raw Bytes (.bytes)", "value.bytes", b""),
        ],
    ),
    (
        "Integers",
        [
            ("Signed 8-bit (.i8)", "value.i8", b"0\n"),
            ("Signed 16-bit (.i16)", "value.i16", b"0\n"),
            ("Signed 32-bit (.i32)", "value.i32", b"0\n"),
            ("Signed 64-bit (.i64)", "value.i64", b"0\n"),
            ("Signed 128-bit (.i128)", "value.i128", b"0\n"),
            ("Unsigned 8-bit (.u8)", "value.u8", b"0\n"),
            ("Unsigned 16-bit (.u16)", "value.u16", b"0\n"),
            ("Unsigned 32-bit (.u32)", "value.u32", b"0\n"),
            ("Unsigned 64-bit (.u64)", "value.u64", b"0\n"),
            ("Unsigned 128-bit (.u128)", "value.u128", b"0\n"),
        ],
    ),
    (
        "Decimals & Floats",
        [
            ("Float 32-bit (.f32)", "value.f32", b"0.0\n"),
            ("Float 64-bit (.f64)", "value.f64", b"0.0\n"),
            ("Exact Decimal (.dec)", "value.dec", b"0\n"),
        ],
    ),
    (
        "Temporal",
        [
            ("Date (.date)", "value.date", b"__TODAY__"),
            ("Time (.time)", "value.time", b"00:00:00Z\n"),
            ("DateTime (.datetime)", "value.datetime", b"__NOW__"),
            ("Duration (.duration)", "value.duration", b"PT0S\n"),
        ],
    ),
    (
        "Locators",
        [
            ("UUID (.uuid)", "id.uuid", b"__UUID__"),
            ("URI (.uri)", "link.uri", b"https://example.com\n"),
            ("POSIX Path (.path)", "target.path", b"/\n"),
        ],
    ),
    (
        "Composites",
        [
            ("List (.list)", "items.list", b"[]\n"),
            ("Typed List of i32 (.i32.list)", "samples.i32.list", b"[]\n"),
            ("Set (.set)", "items.set", b"[]\n"),
            ("Dictionary (.dict)", "data.dict", b"{}\n"),
            ("Record (.record)", "entry.record", b"{}\n"),
            ("Workspace Reference (.ref)", "link.ref", b"00000000-0000-0000-0000-000000000000\n"),
            ("Civil Application (.cwapp)", "App.cwapp", b"{}\n"),
        ],
    ),
]


def _uri_to_path(uri: str) -> str | None:
    if not uri or not uri.startswith("file://"):
        return None
    return os.path.abspath(unquote(urlparse(uri).path))


def _civil_bin(name: str) -> str:
    local = os.path.expanduser(os.path.join("~/.local/bin", name))
    return local if os.path.exists(local) else name


def _open_folder_in_files(folder_path: str) -> None:
    try:
        uri = Gio.File.new_for_path(os.path.abspath(folder_path)).get_uri()
        Gio.AppInfo.launch_default_for_uri(uri, None)
        return
    except Exception:
        pass
    if shutil.which("nautilus"):
        subprocess.Popen(["nautilus", folder_path])
    elif shutil.which("xdg-open"):
        subprocess.Popen(["xdg-open", folder_path])


def _is_inside_a_workspace(path: str | None) -> bool:
    if not path:
        return False
    norm = os.path.abspath(path).rstrip("/")
    root = WORKSPACES_ROOT.rstrip("/")
    # Must be inside ~/Workspaces/<workspace> (or a subfolder of it), not ~/Workspaces root itself
    if not norm.startswith(root + "/"):
        return False
    rel = norm[len(root) + 1 :]
    first = rel.split("/", 1)[0]
    return bool(first) and not first.startswith(".")


def _is_inside_system_dir(path: str | None) -> bool:
    if not _is_inside_a_workspace(path):
        return False
    assert path is not None
    norm = os.path.abspath(path).rstrip("/")
    root = WORKSPACES_ROOT.rstrip("/")
    rel = norm[len(root) + 1 :]
    parts = rel.split("/", 2)
    return len(parts) >= 2 and parts[1] == "System"


def _is_runnable_civil_folder(path: str | None) -> bool:
    if not path or not os.path.isdir(path):
        return False
    markers = ("View.chain", "UI.chain", "view.chain.dict", "view.dict", "rules.dict", "Rules")
    return any(os.path.exists(os.path.join(path, m)) for m in markers)


def _clean_app_stem(name: str) -> str:
    stem = name
    if stem.endswith(".cwapp") and len(stem) > len(".cwapp"):
        stem = stem[: -len(".cwapp")]
    return stem or name


def _is_packed_cwapp(path: str | None) -> bool:
    if not path or not os.path.isfile(path):
        return False
    try:
        with open(path, "rb") as fh:
            head = fh.read(4)
    except OSError:
        return False
    return head in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")


def _resolve_cwapp_folder(cwapp_path: str) -> str | None:
    raw_abs = os.path.abspath(os.path.expanduser(cwapp_path))
    if not (os.path.isfile(raw_abs) and raw_abs.endswith(".cwapp")):
        return None
    if _is_packed_cwapp(raw_abs):
        return None
    data: dict[str, object] = {}
    try:
        with open(raw_abs, "r", encoding="utf-8") as fh:
            stripped = fh.read().strip()
        if stripped:
            if stripped.startswith("{"):
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    data = parsed
            else:
                data = {"folder": stripped}
    except Exception:
        data = {}

    parent = os.path.dirname(raw_abs)
    stem = os.path.basename(raw_abs)[: -len(".cwapp")]
    explicit = data.get("folder") or data.get("target") or data.get("path")
    if isinstance(explicit, str) and explicit.strip():
        t = explicit.strip()
        m = _WS_URI_RE.match(t)
        if m or _UUID_RE.match(t):
            ws_name: str | None = m.group(1) if m else None
            oid = m.group(2) if m else t
            if ws_name in (None, "self"):
                root_prefix = WORKSPACES_ROOT.rstrip("/") + "/"
                if raw_abs.startswith(root_prefix):
                    ws_name = raw_abs[len(root_prefix) :].split("/", 1)[0]
            if ws_name:
                obj_file = os.path.join(WORKSPACES_ROOT, ws_name, "System", "objects.dict")
                if os.path.isfile(obj_file):
                    try:
                        with open(obj_file, "r", encoding="utf-8") as fh:
                            objects = json.load(fh)
                        obj = objects.get(oid)
                        if isinstance(obj, dict) and isinstance(obj.get("virtual_path"), str):
                            host = os.path.join(
                                WORKSPACES_ROOT, ws_name, obj["virtual_path"].lstrip("/")
                            )
                            if os.path.isdir(host):
                                return os.path.abspath(host)
                    except Exception:
                        pass
            return None
        if t.startswith("/") and not os.path.isdir(t):
            root_prefix = WORKSPACES_ROOT.rstrip("/") + "/"
            if raw_abs.startswith(root_prefix):
                ws_name = raw_abs[len(root_prefix) :].split("/", 1)[0]
                ws_cand = os.path.abspath(os.path.join(WORKSPACES_ROOT, ws_name, t.lstrip("/")))
                if os.path.isdir(ws_cand):
                    return ws_cand
        cand = os.path.abspath(os.path.join(parent, os.path.expanduser(t)))
        return cand if os.path.isdir(cand) else None

    visible_sibling = os.path.join(parent, stem)
    if os.path.isdir(visible_sibling):
        return visible_sibling
    if _is_runnable_civil_folder(parent):
        return parent
    return None


def _unique_path(folder: str, default_name: str) -> str:
    cand = os.path.join(folder, default_name)
    if not os.path.exists(cand):
        return cand
    dot_idx = default_name.find(".")
    stem = default_name[:dot_idx] if dot_idx > 0 else default_name
    ext = default_name[dot_idx:] if dot_idx > 0 else ""
    n = 2
    while True:
        cand = os.path.join(folder, f"{stem}_{n}{ext}")
        if not os.path.exists(cand):
            return cand
        n += 1


def _materialize_bytes(raw: bytes) -> bytes:
    if raw == b"__UUID__":
        return (str(uuid.uuid4()) + "\n").encode("utf-8")
    if raw == b"__TODAY__":
        return (dt.date.today().isoformat() + "\n").encode("utf-8")
    if raw == b"__NOW__":
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        return (now + "\n").encode("utf-8")
    return raw


class CivilWorkspacesMenuProvider(GObject.GObject, Nautilus.MenuProvider):
    """Context-aware Civil Workspaces right-click actions for ~/Workspaces/** and .cwapp apps."""

    def _on_create_typed(self, _menu_item, folder_path: str, default_name: str, template_bytes: bytes) -> None:
        target = _unique_path(folder_path, default_name)
        try:
            with open(target, "wb") as fh:
                fh.write(_materialize_bytes(template_bytes))
            subprocess.Popen([_civil_bin("civil-workspace-inspector"), target])
        except OSError:
            pass

    def _on_inspect(self, _menu_item, target_path: str) -> None:
        try:
            subprocess.Popen([_civil_bin("civil-workspace-inspector"), target_path])
        except OSError:
            pass

    def _on_launch_folder(self, _menu_item, folder_path: str) -> None:
        try:
            subprocess.Popen([_civil_bin("civil-launcher"), folder_path])
        except OSError:
            pass

    def _on_open_normal_folder(self, _menu_item, folder_path: str) -> None:
        _open_folder_in_files(folder_path)

    def _on_confirm_pack(self, _menu_item, target_path: str) -> None:
        try:
            subprocess.Popen([_civil_bin("civil-launcher"), "--confirm-pack", target_path])
        except OSError:
            pass

    def _on_create_cwapp_shortcut(self, _menu_item, folder_path: str) -> None:
        folder_abs = os.path.abspath(folder_path.rstrip("/"))
        if not os.path.isdir(folder_abs):
            return
        parent = os.path.dirname(folder_abs)
        stem = _clean_app_stem(os.path.basename(folder_abs))
        cwapp_file = os.path.join(parent, f"{stem}.cwapp")
        if os.path.exists(cwapp_file):
            return
        try:
            with open(cwapp_file, "wb") as fh:
                fh.write(b"{}\n")
        except OSError:
            pass

    def _on_confirm_unpack(self, _menu_item, target_path: str) -> None:
        try:
            subprocess.Popen([_civil_bin("civil-launcher"), "--confirm-unpack", target_path])
        except OSError:
            pass

    def get_background_items(self, current_folder: Nautilus.FileInfo) -> list[Nautilus.MenuItem]:
        folder_path = _uri_to_path(current_folder.get_uri())
        if not _is_inside_a_workspace(folder_path):
            return []

        top_item = Nautilus.MenuItem(
            name="CivilWorkspaces::NewCivilValue",
            label="New Civil Value",
            tip="Create a new typed Civil Workspace value in this folder",
        )
        top_menu = Nautilus.Menu()
        top_item.set_submenu(top_menu)

        for group_name, entries in TYPE_GROUPS:
            grp_item = Nautilus.MenuItem(
                name=f"CivilWorkspaces::Group::{group_name}",
                label=group_name,
            )
            grp_menu = Nautilus.Menu()
            grp_item.set_submenu(grp_menu)
            for label, fname, content in entries:
                item = Nautilus.MenuItem(
                    name=f"CivilWorkspaces::Create::{fname}",
                    label=label,
                )
                item.connect("activate", self._on_create_typed, folder_path, fname, content)
                grp_menu.append_item(item)
            top_menu.append_item(grp_item)

        items: list[Nautilus.MenuItem] = [top_item]
        if _is_runnable_civil_folder(folder_path):
            launch_item = Nautilus.MenuItem(
                name="CivilWorkspaces::LaunchCurrentFolder",
                label="Open Folder in Civil Launcher",
                tip="Open this Civil application folder in Civil Launcher",
            )
            launch_item.connect("activate", self._on_launch_folder, folder_path)
            items.append(launch_item)
        return items

    def get_file_items(self, files: list[Nautilus.FileInfo]) -> list[Nautilus.MenuItem]:
        if len(files) != 1:
            return []
        target = _uri_to_path(files[0].get_uri())
        if not target:
            return []

        if not files[0].is_directory():
            items: list[Nautilus.MenuItem] = []
            if target.endswith(".cwapp"):
                launch_item = Nautilus.MenuItem(
                    name="CivilWorkspaces::LaunchCwapp",
                    label="Open in Civil Launcher",
                    tip="Launch this Civil application in Civil Launcher",
                )
                launch_item.connect("activate", self._on_launch_folder, target)
                items.append(launch_item)

                if _is_packed_cwapp(target):
                    unpack_item = Nautilus.MenuItem(
                        name="CivilWorkspaces::UnpackCwapp",
                        label="Unpack .cwapp",
                        tip="Extract this packed .cwapp ZIP into a side-by-side folder and reset .cwapp to an unpacked stub",
                    )
                    unpack_item.connect("activate", self._on_confirm_unpack, target)
                    items.append(unpack_item)

                    sibling_dir = os.path.join(
                        os.path.dirname(target),
                        _clean_app_stem(os.path.basename(target)),
                    )
                    if os.path.isdir(sibling_dir):
                        repack_item = Nautilus.MenuItem(
                            name="CivilWorkspaces::RepackCwapp",
                            label="Re-pack Folder into .cwapp…",
                            tip="Re-pack the side-by-side Civil app folder into this .cwapp ZIP bundle",
                        )
                        repack_item.connect("activate", self._on_confirm_pack, sibling_dir)
                        items.append(repack_item)

                        folder_item = Nautilus.MenuItem(
                            name="CivilWorkspaces::OpenAsNormalFolder",
                            label="Open External Folder in Files",
                            tip="Browse and edit the side-by-side Civil app folder in Files",
                        )
                        folder_item.connect("activate", self._on_open_normal_folder, sibling_dir)
                        items.append(folder_item)
                else:
                    app_folder = _resolve_cwapp_folder(target)
                    if app_folder and os.path.isdir(app_folder):
                        pack_item = Nautilus.MenuItem(
                            name="CivilWorkspaces::PackCwapp",
                            label="Pack into .cwapp…",
                            tip="Pack the Civil app folder into a self-contained .cwapp ZIP bundle",
                        )
                        pack_item.connect("activate", self._on_confirm_pack, target)
                        items.append(pack_item)

                        folder_item = Nautilus.MenuItem(
                            name="CivilWorkspaces::OpenAsNormalFolder",
                            label="Open App Folder in Files",
                            tip="Browse and edit the underlying Civil app folder in Files",
                        )
                        folder_item.connect("activate", self._on_open_normal_folder, app_folder)
                        items.append(folder_item)

            if _is_inside_a_workspace(target):
                inspect_item = Nautilus.MenuItem(
                    name="CivilWorkspaces::InspectFile",
                    label="Inspect in Civil Workspaces",
                    tip="Open typed value, object ID, and .cws.dict metadata inspector",
                )
                inspect_item.connect("activate", self._on_inspect, target)
                items.append(inspect_item)
            return items

        inside_ws = _is_inside_a_workspace(target)
        runnable = _is_runnable_civil_folder(target)
        if not inside_ws and not runnable:
            return []

        items = []
        label = "Open in Civil Launcher" if runnable else "Open Folder in Civil Launcher"
        launch_item = Nautilus.MenuItem(
            name="CivilWorkspaces::LaunchSelectedFolder",
            label=label,
            tip="Open this folder in Civil Launcher",
        )
        launch_item.connect("activate", self._on_launch_folder, target)
        items.append(launch_item)

        if runnable and not _is_inside_system_dir(target):
            bname = os.path.basename(target.rstrip("/"))
            if not bname.startswith("."):
                pack_item = Nautilus.MenuItem(
                    name="CivilWorkspaces::PackFolderToCwapp",
                    label="Pack into .cwapp…",
                    tip="Pack this Civil app folder into a self-contained .cwapp ZIP bundle",
                )
                pack_item.connect("activate", self._on_confirm_pack, target)
                items.append(pack_item)

                sibling_cwapp = os.path.join(
                    os.path.dirname(target.rstrip("/")), f"{_clean_app_stem(bname)}.cwapp"
                )
                if not bname.endswith(".cwapp") and not os.path.exists(sibling_cwapp):
                    shortcut_item = Nautilus.MenuItem(
                        name="CivilWorkspaces::CreateCwappLauncher",
                        label="Create Unpacked .cwapp Launcher",
                        tip="Create a 3-byte side-by-side .cwapp launcher stub beside this folder",
                    )
                    shortcut_item.connect("activate", self._on_create_cwapp_shortcut, target)
                    items.append(shortcut_item)

        if inside_ws:
            inspect_item = Nautilus.MenuItem(
                name="CivilWorkspaces::InspectFolder",
                label="Inspect in Civil Workspaces",
                tip="Inspect this folder in Civil Workspaces Inspector",
            )
            inspect_item.connect("activate", self._on_inspect, target)
            items.append(inspect_item)
        return items
