"""Command-line interface (`cws`) for managing Civil Workspaces and Fedora desktop integration."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from typing import Any

from gi.repository import Gio, GLib

from . import DBUS_IFACE, DBUS_NAME, DBUS_PATH, EXTENSION_UUID
from .backing import BackingDir
from .manager import WorkspaceManager, default_workspaces_root
from .mounts import MountRegistry
from .store import WorkspaceStore
from .templates import install_civil_templates, resolve_templates_dir


def _repo_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))


class DaemonClient:
    """Calls `civil-workspacesd` over session D-Bus when active; falls back locally otherwise."""

    def __init__(self, workspaces_root: str | None = None, prefer_dbus: bool = True) -> None:
        self.workspaces_root = os.path.abspath(workspaces_root or default_workspaces_root())
        self.prefer_dbus = prefer_dbus and (workspaces_root is None)
        self._proxy: Gio.DBusProxy | None = None

    def _get_proxy(self) -> Gio.DBusProxy | None:
        if not self.prefer_dbus:
            return None
        if self._proxy is not None:
            return self._proxy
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
            if proxy.get_name_owner() is None:
                return None
            self._proxy = proxy
            return proxy
        except Exception:
            return None

    def _call_dbus(self, method: str, variant: GLib.Variant | None = None) -> Any | None:
        proxy = self._get_proxy()
        if proxy is None:
            return None
        res = proxy.call_sync(method, variant, Gio.DBusCallFlags.NONE, 10000, None)
        payload = res.unpack()[0]
        return json.loads(payload)

    def _local_mgr(self) -> WorkspaceManager:
        return WorkspaceManager(workspaces_root=self.workspaces_root)

    def list_workspaces(self) -> list[dict[str, Any]]:
        out = self._call_dbus("ListWorkspaces")
        if out is not None:
            return out
        return self._local_mgr().list_workspaces()

    def create_workspace(self, name: str, adopt_non_empty: bool = False) -> dict[str, Any]:
        out = self._call_dbus("CreateWorkspace", GLib.Variant("(sb)", (name, adopt_non_empty)))
        if out is not None:
            return out
        return self._local_mgr().create_workspace(
            name, auto_mount=True, mount_now=False, adopt_non_empty=adopt_non_empty
        )

    def mount_workspace(self, name: str) -> dict[str, Any]:
        out = self._call_dbus("MountWorkspace", GLib.Variant("(s)", (name,)))
        if out is not None:
            return out
        raise RuntimeError(
            "civil-workspacesd is not running. Start it with `systemctl --user start civil-workspaces.service` "
            "or run `civil-workspacesd`."
        )

    def unmount_workspace(self, name: str) -> dict[str, Any]:
        out = self._call_dbus("UnmountWorkspace", GLib.Variant("(s)", (name,)))
        if out is not None:
            return out
        return self._local_mgr().unmount_workspace(name)

    def delete_workspace(self, name: str, purge: bool = False) -> dict[str, Any]:
        out = self._call_dbus("DeleteWorkspace", GLib.Variant("(sb)", (name, purge)))
        if out is not None:
            return out
        return self._local_mgr().delete_workspace(name, purge=purge)

    def inspect_path(self, path: str) -> dict[str, Any]:
        abs_p = os.path.abspath(os.path.expanduser(path))
        out = self._call_dbus("InspectPath", GLib.Variant("(s)", (abs_p,)))
        if out is not None:
            return out
        return self._local_mgr().inspect_path(abs_p)

    def convert_path(self, path: str, target_type: str, rename_suffix: bool = True) -> dict[str, Any]:
        abs_p = os.path.abspath(os.path.expanduser(path))
        out = self._call_dbus(
            "ConvertPath", GLib.Variant("(ssb)", (abs_p, target_type, rename_suffix))
        )
        if out is not None:
            return out
        return self._local_mgr().convert_path(abs_p, target_type, rename_suffix=rename_suffix)

    def list_conflicts(self, workspace: str) -> list[dict[str, Any]]:
        out = self._call_dbus("ListConflicts", GLib.Variant("(s)", (workspace,)))
        if out is not None:
            return out
        return self._local_mgr().list_conflicts(workspace)

    def resolve_conflict(self, workspace: str, conflict_id: str, strategy: str) -> dict[str, Any]:
        out = self._call_dbus(
            "ResolveConflict", GLib.Variant("(sss)", (workspace, conflict_id, strategy))
        )
        if out is not None:
            return out
        return self._local_mgr().resolve_conflict(workspace, conflict_id, strategy)

    def set_show_system(self, workspace: str, show: bool) -> dict[str, Any]:
        out = self._call_dbus("SetShowSystem", GLib.Variant("(sb)", (workspace, bool(show))))
        if out is not None:
            return out
        return self._local_mgr().set_show_system(workspace, bool(show))


def open_in_files(path: str) -> None:
    uri = Gio.File.new_for_path(os.path.abspath(path)).get_uri()
    try:
        Gio.AppInfo.launch_default_for_uri(uri, None)
        return
    except Exception:
        pass
    if shutil.which("xdg-open"):
        subprocess.Popen(["xdg-open", path])
    elif shutil.which("nautilus"):
        subprocess.Popen(["nautilus", path])


def install_desktop_integration(
    *,
    home_dir: str | None = None,
    enable_service: bool = False,
    enable_extension: bool = False,
    install_templates: bool = True,
) -> dict[str, Any]:
    """Install user-space bins, systemd unit, MIME XML, .desktop, icons, and GNOME Shell 51 extension."""
    home = os.path.abspath(os.path.expanduser(home_dir or "~"))
    repo = _repo_root()
    assets = os.path.join(repo, "assets")
    installed: dict[str, Any] = {"home": home, "files": []}

    # 1. Symlink CLI / daemon / inspector / launcher scripts into ~/.local/bin
    local_bin = os.path.join(home, ".local", "bin")
    os.makedirs(local_bin, exist_ok=True)
    for exe in ("cws", "civil-workspacesd", "civil-workspace-inspector", "civil-launcher"):
        src = os.path.join(repo, "bin", exe)
        dst = os.path.join(local_bin, exe)
        if os.path.lexists(dst):
            os.unlink(dst)
        os.symlink(src, dst)
        installed["files"].append(dst)

    # 2. systemd --user service
    systemd_dir = os.path.join(home, ".config", "systemd", "user")
    os.makedirs(systemd_dir, exist_ok=True)
    svc_dst = os.path.join(systemd_dir, "civil-workspaces.service")
    with open(os.path.join(assets, "systemd", "civil-workspaces.service"), encoding="utf-8") as fh:
        svc_text = fh.read()
    if home_dir is not None:
        svc_text = svc_text.replace("%h/.local/bin/civil-workspacesd", os.path.join(local_bin, "civil-workspacesd"))
    with open(svc_dst, "w", encoding="utf-8") as fh:
        fh.write(svc_text)
    installed["files"].append(svc_dst)

    # 2b. D-Bus session activation service
    dbus_dir = os.path.join(home, ".local", "share", "dbus-1", "services")
    os.makedirs(dbus_dir, exist_ok=True)
    dbus_dst = os.path.join(dbus_dir, "in.tagme.civil.workspaces1.service")
    with open(os.path.join(assets, "dbus", "in.tagme.civil.workspaces1.service"), encoding="utf-8") as fh:
        dbus_text = fh.read()
    dbus_text = dbus_text.replace("__CIVIL_DAEMON_BIN__", os.path.join(local_bin, "civil-workspacesd"))
    with open(dbus_dst, "w", encoding="utf-8") as fh:
        fh.write(dbus_text)
    installed["files"].append(dbus_dst)

    # 3. XDG MIME package
    mime_pkg_dir = os.path.join(home, ".local", "share", "mime", "packages")
    os.makedirs(mime_pkg_dir, exist_ok=True)
    mime_dst = os.path.join(mime_pkg_dir, "civil-workspaces.xml")
    shutil.copy2(os.path.join(assets, "mime", "civil-workspaces.xml"), mime_dst)
    installed["files"].append(mime_dst)
    if shutil.which("update-mime-database"):
        subprocess.run(["update-mime-database", os.path.join(home, ".local", "share", "mime")], check=False)

    # 4. Hicolor icons (nearest-neighbor PNGs from Civil favicon.ico)
    src_hicolor = os.path.join(assets, "icons", "hicolor")
    dst_hicolor = os.path.join(home, ".local", "share", "icons", "hicolor")
    for root, _dirs, files in os.walk(src_hicolor):
        rel = os.path.relpath(root, src_hicolor)
        out_dir = os.path.join(dst_hicolor, rel)
        os.makedirs(out_dir, exist_ok=True)
        for f in files:
            dst_f = os.path.join(out_dir, f)
            shutil.copy2(os.path.join(root, f), dst_f)
            installed["files"].append(dst_f)
    if shutil.which("gtk4-update-icon-cache"):
        subprocess.run(["gtk4-update-icon-cache", "-q", "-t", "-f", dst_hicolor], check=False)

    # 5. Desktop launchers for Civil Workspace Inspector & Civil Launcher
    apps_dir = os.path.join(home, ".local", "share", "applications")
    os.makedirs(apps_dir, exist_ok=True)
    desktop_dst = os.path.join(apps_dir, "in.tagme.civil.inspector.desktop")
    with open(
        os.path.join(assets, "applications", "in.tagme.civil.inspector.desktop"), encoding="utf-8"
    ) as fh:
        desktop_text = fh.read()
    desktop_text = desktop_text.replace(
        "Exec=civil-workspace-inspector %F",
        f"Exec={os.path.join(local_bin, 'civil-workspace-inspector')} %F",
    )
    with open(desktop_dst, "w", encoding="utf-8") as fh:
        fh.write(desktop_text)
    installed["files"].append(desktop_dst)

    launcher_desktop_dst = os.path.join(apps_dir, "in.tagme.civil.launcher.desktop")
    with open(
        os.path.join(assets, "applications", "in.tagme.civil.launcher.desktop"), encoding="utf-8"
    ) as fh:
        launcher_desktop_text = fh.read()
    launcher_desktop_text = launcher_desktop_text.replace(
        "Exec=civil-launcher %F",
        f"Exec={os.path.join(local_bin, 'civil-launcher')} %F",
    )
    with open(launcher_desktop_dst, "w", encoding="utf-8") as fh:
        fh.write(launcher_desktop_text)
    installed["files"].append(launcher_desktop_dst)

    if shutil.which("update-desktop-database"):
        subprocess.run(["update-desktop-database", apps_dir], check=False)

    # 6. GNOME Shell 51 Top Bar Extension
    ext_src = os.path.join(assets, "gnome-extension", EXTENSION_UUID)
    ext_dst = os.path.join(home, ".local", "share", "gnome-shell", "extensions", EXTENSION_UUID)
    if os.path.exists(ext_dst):
        shutil.rmtree(ext_dst)
    shutil.copytree(ext_src, ext_dst)
    installed["extension_dir"] = ext_dst

    # 7. Nautilus Python Extension (scoped strictly to ~/Workspaces/** when nautilus-python is present)
    naut_src = os.path.join(assets, "nautilus-extension", "civil_workspaces_nautilus.py")
    naut_dir = os.path.join(home, ".local", "share", "nautilus-python", "extensions")
    os.makedirs(naut_dir, exist_ok=True)
    naut_dst = os.path.join(naut_dir, "civil_workspaces_nautilus.py")
    shutil.copy2(naut_src, naut_dst)
    installed["nautilus_extension"] = naut_dst
    installed["files"].append(naut_dst)

    # 8. Organized GNOME Files New Document templates (~/Templates/Civil/)
    if install_templates:
        tmpl_files = install_civil_templates(home)
        installed["templates_dir"] = os.path.join(resolve_templates_dir(home), "Civil")
        installed["template_count"] = len(tmpl_files)
        installed["files"].extend(tmpl_files)

    # Ensure ~/Workspaces exists
    ws_root = os.path.join(home, "Workspaces")
    os.makedirs(ws_root, exist_ok=True)
    installed["workspaces_root"] = ws_root

    if enable_service and home_dir is None and shutil.which("systemctl"):
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
        subprocess.run(["systemctl", "--user", "enable", "--now", "civil-workspaces.service"], check=False)

    if enable_extension and home_dir is None and shutil.which("gnome-extensions"):
        res = subprocess.run(
            ["gnome-extensions", "enable", EXTENSION_UUID],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        installed["extension_enable_rc"] = res.returncode
        if res.returncode != 0:
            installed["extension_enable_note"] = (
                "Extension installed in ~/.local/share/gnome-shell/extensions/civil-workspaces@tagmein/. "
                "On Wayland, log out and back in once so GNOME Shell discovers the new extension, "
                "then run `gnome-extensions enable civil-workspaces@tagmein` (or it will auto-activate if pre-enabled)."
            )
    return installed


def uninstall_desktop_integration(*, home_dir: str | None = None) -> dict[str, Any]:
    home = os.path.abspath(os.path.expanduser(home_dir or "~"))
    removed: list[str] = []
    if home_dir is None and shutil.which("systemctl"):
        subprocess.run(["systemctl", "--user", "disable", "--now", "civil-workspaces.service"], check=False)
    if home_dir is None and shutil.which("gnome-extensions"):
        subprocess.run(["gnome-extensions", "disable", EXTENSION_UUID], check=False)

    targets = [
        os.path.join(home, ".local", "bin", "cws"),
        os.path.join(home, ".local", "bin", "civil-workspacesd"),
        os.path.join(home, ".local", "bin", "civil-workspace-inspector"),
        os.path.join(home, ".local", "bin", "civil-launcher"),
        os.path.join(home, ".config", "systemd", "user", "civil-workspaces.service"),
        os.path.join(home, ".local", "share", "dbus-1", "services", "in.tagme.civil.workspaces1.service"),
        os.path.join(home, ".local", "share", "mime", "packages", "civil-workspaces.xml"),
        os.path.join(home, ".local", "share", "applications", "in.tagme.civil.inspector.desktop"),
        os.path.join(home, ".local", "share", "applications", "in.tagme.civil.launcher.desktop"),
        os.path.join(home, ".local", "share", "gnome-shell", "extensions", EXTENSION_UUID),
        os.path.join(home, ".local", "share", "nautilus-python", "extensions", "civil_workspaces_nautilus.py"),
        os.path.join(resolve_templates_dir(home), "Civil"),
    ]
    for path in targets:
        if os.path.islink(path) or os.path.isfile(path):
            os.unlink(path)
            removed.append(path)
        elif os.path.isdir(path):
            shutil.rmtree(path)
            removed.append(path)
    return {"removed": removed}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cws", description="Civil Workspaces CLI")
    parser.add_argument("--root", default=None, help="Override ~/Workspaces root directory")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", aliases=["status"], help="List named workspaces")

    p_create = sub.add_parser("create", help="Create and mount a named workspace")
    p_create.add_argument("name", help="Workspace name (e.g. home, office, ford-escape-maintenance)")

    p_init = sub.add_parser("init", help="Adopt an existing non-empty directory as a Civil workspace")
    p_init.add_argument("name", help="Directory name inside ~/Workspaces")

    p_mount = sub.add_parser("mount", help="Mount a named workspace")
    p_mount.add_argument("name")

    p_unmount = sub.add_parser("unmount", help="Unmount a named workspace")
    p_unmount.add_argument("name")

    p_del = sub.add_parser("delete", help="Unmount and remove a workspace (requires confirmation)")
    p_del.add_argument("name")
    p_del.add_argument("--purge", action="store_true", help="Permanently delete instead of moving to Trash")
    p_del.add_argument("--yes", "-y", action="store_true", help="Skip interactive confirmation prompt")

    p_open = sub.add_parser("open", help="Open a workspace in Fedora Files")
    p_open.add_argument("name", nargs="?", default=None, help="Workspace name (omit to open ~/Workspaces)")

    p_launch = sub.add_parser("launch", help="Open Civil Launcher Home or launch a Civil folder / .cwapp")
    p_launch.add_argument(
        "folder",
        nargs="?",
        default=None,
        help="Optional path to Civil folder or .cwapp file (omit to open Civil Launcher Home)",
    )
    p_launch.add_argument("--session", default=None, help="Attach to a specific session folder name")
    p_launch.add_argument("--new-session", action="store_true", help="Create a new isolated session")
    p_launch.add_argument("--detach", action="store_true", help="Launch Civil Launcher in the background")

    p_pack = sub.add_parser(
        "pack",
        help="Pack a Civil app folder into a self-contained <Name>.cwapp ZIP bundle (or unpacked stub)",
    )
    p_pack.add_argument("folder", help="Path to Civil app folder or unpacked .cwapp stub")
    p_pack.add_argument(
        "--delete-folder",
        action="store_true",
        help="Delete external source folder after packing into .cwapp ZIP",
    )
    p_pack.add_argument(
        "--unpacked",
        action="store_true",
        help="Write a 3-byte unpacked side-by-side .cwapp launcher stub instead of a ZIP bundle",
    )

    p_unpack = sub.add_parser(
        "unpack",
        help="Unpack a packed .cwapp ZIP bundle into a side-by-side folder and reset .cwapp to a 3-byte stub",
    )
    p_unpack.add_argument("cwapp_file", help="Path to .cwapp file")
    p_unpack.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite existing sibling folder if present",
    )

    p_sys = sub.add_parser("show-system", help="Show or hide the System folder in a mounted workspace's root listing")
    p_sys.add_argument("name", help="Workspace name")
    p_sys.add_argument("--off", action="store_true", help="Hide System from root listing (default)")

    p_inspect = sub.add_parser("inspect", help="Open GTK4 Inspector for a path (or Workspace Dashboard)")
    p_inspect.add_argument(
        "path",
        nargs="?",
        default=None,
        help="Optional path inside ~/Workspaces/<name> (omit to open Workspace Dashboard)",
    )
    p_inspect.add_argument(
        "--print",
        "--cli",
        action="store_true",
        dest="as_text",
        help="Print metadata to terminal instead of opening GTK4 Inspector",
    )
    p_inspect.add_argument(
        "--detach",
        action="store_true",
        help="Launch Civil Workspace Inspector in the background",
    )

    p_about = sub.add_parser("about", help="Open the About Civil Workspaces modal")
    p_about.add_argument("--detach", action="store_true", help="Open About modal in the background")

    p_conv = sub.add_parser("convert", help="Explicitly convert a typed file to another Civil type")
    p_conv.add_argument("path")
    p_conv.add_argument("target_type")
    p_conv.add_argument("--keep-name", action="store_true", help="Do not rename filename suffix")

    p_mm = sub.add_parser("mount-map", help="Validate and preview a mount definition before applying")
    mm_sub = p_mm.add_subparsers(dest="mm_cmd", required=True)
    p_mm_prev = mm_sub.add_parser("preview", help="Preview a mount definition file")
    p_mm_prev.add_argument("workspace")
    p_mm_prev.add_argument("spec_file")

    p_conf = sub.add_parser("conflicts", help="List active conflicts in a workspace")
    p_conf.add_argument("workspace")

    p_res = sub.add_parser("resolve", help="Resolve a workspace conflict")
    p_res.add_argument("workspace")
    p_res.add_argument("conflict_id")
    grp = p_res.add_mutually_exclusive_group(required=True)
    grp.add_argument("--keep-workspace", action="store_true")
    grp.add_argument("--keep-source", action="store_true")

    p_inst = sub.add_parser("install-desktop", help="Install Fedora user service, MIME types, icons, and top bar extension")
    p_inst.add_argument("--home", default=None, help="Target home directory (defaults to ~)")
    p_inst.add_argument("--enable-service", action="store_true", help="Enable and start civil-workspaces.service")
    p_inst.add_argument("--enable-extension", action="store_true", help="Enable GNOME Shell top bar extension")
    p_inst.add_argument("--no-templates", action="store_true", help="Skip installing ~/Templates/Civil/ New Document templates")

    p_uninst = sub.add_parser("uninstall-desktop", help="Remove Fedora desktop integration files")
    p_uninst.add_argument("--home", default=None, help="Target home directory")

    args = parser.parse_args(argv)
    client = DaemonClient(workspaces_root=args.root)

    try:
        if args.cmd in ("list", "status"):
            workspaces = client.list_workspaces()
            if args.as_json:
                print(json.dumps(workspaces, indent=2))
                return 0
            if not workspaces:
                print(f"No workspaces found in {client.workspaces_root}. Create one with `cws create <name>` or `mkdir {client.workspaces_root}/<name>`.")
                return 0
            print(f"{'WORKSPACE':<28} {'STATUS':<11} {'MOUNTS':<7} {'CONFLICTS':<10} {'OBJECTS':<8} PATH")
            for ws in workspaces:
                if not ws.get("initialized", True):
                    st_str = "uninit"
                else:
                    st_str = "mounted" if ws.get("mounted") else "unmounted"
                print(
                    f"{ws['name']:<28} {st_str:<11} {ws.get('mount_count', 0):<7} "
                    f"{ws.get('conflict_count', 0):<10} {ws.get('object_count', 0):<8} {ws['path']}"
                )
            return 0

        if args.cmd == "create":
            res = client.create_workspace(args.name, adopt_non_empty=False)
            print(json.dumps(res, indent=2) if args.as_json else f"Created workspace '{res['name']}' at {res['path']} (mounted={res.get('mounted')})")
            return 0

        if args.cmd == "init":
            res = client.create_workspace(args.name, adopt_non_empty=True)
            print(json.dumps(res, indent=2) if args.as_json else f"Initialized workspace '{res['name']}' at {res['path']} (mounted={res.get('mounted')})")
            return 0

        if args.cmd == "mount":
            res = client.mount_workspace(args.name)
            print(json.dumps(res, indent=2) if args.as_json else f"Mounted '{res['name']}' at {res['path']}")
            return 0

        if args.cmd == "unmount":
            res = client.unmount_workspace(args.name)
            print(json.dumps(res, indent=2) if args.as_json else f"Unmounted '{res['name']}'")
            return 0

        if args.cmd == "delete":
            if not args.yes:
                mode_label = "PERMANENTLY DELETE" if args.purge else "unmount and move to Trash"
                ans = input(f"Confirm {mode_label} workspace '{args.name}'? [y/N]: ").strip().lower()
                if ans not in ("y", "yes"):
                    print("Aborted.")
                    return 1
            res = client.delete_workspace(args.name, purge=args.purge)
            print(json.dumps(res, indent=2) if args.as_json else f"Workspace '{res['name']}' {res['action']}.")
            return 0

        if args.cmd == "open":
            if not args.name:
                open_in_files(client.workspaces_root)
                return 0
            ws_path = os.path.join(client.workspaces_root, args.name)
            try:
                info = next((w for w in client.list_workspaces() if w["name"] == args.name), None)
                if info and not info.get("mounted"):
                    try:
                        client.mount_workspace(args.name)
                    except Exception:
                        pass
            except Exception:
                pass
            open_in_files(ws_path)
            return 0

        if args.cmd == "launch":
            l_argv: list[str] = []
            if args.root:
                l_argv.extend(["--root", args.root])
            if args.folder is not None:
                l_argv.append(os.path.abspath(os.path.expanduser(args.folder)))
            if args.session:
                l_argv.extend(["--session", args.session])
            if args.new_session:
                l_argv.append("--new-session")
            if args.detach:
                cmd = [os.path.join(_repo_root(), "bin", "civil-launcher"), *l_argv]
                subprocess.Popen(cmd)
                return 0
            from .launcher import main as launcher_main

            return launcher_main(l_argv)

        if args.cmd == "pack":
            from .launcher_model import pack_folder_as_cwapp

            res = pack_folder_as_cwapp(
                args.folder,
                delete_folder=args.delete_folder,
                unpacked_stub=args.unpacked,
                workspaces_root=client.workspaces_root,
            )
            if args.as_json:
                print(json.dumps(res, indent=2))
            elif res.get("packed"):
                print(
                    f"Packed {res['cwapp_path']} ({res['size_bytes']} bytes, "
                    f"{res['file_count']} files; deleted_folder={res['deleted_folder']})"
                )
            else:
                print(f"Created unpacked stub {res['cwapp_path']} -> {res['folder_path']}")
            return 0

        if args.cmd == "unpack":
            from .launcher_model import unpack_cwapp_to_folder

            res = unpack_cwapp_to_folder(
                args.cwapp_file,
                overwrite=args.overwrite,
                workspaces_root=client.workspaces_root,
            )
            print(
                json.dumps(res, indent=2)
                if args.as_json
                else f"Unpacked {res['cwapp_path']} -> {res['folder_path']}"
            )
            return 0

        if args.cmd == "show-system":
            show = not args.off
            res = client.set_show_system(args.name, show)
            state_txt = "visible" if show else "hidden (still accessible directly at /System)"
            print(json.dumps(res, indent=2) if args.as_json else f"System folder in '{res['name']}' is now {state_txt}.")
            return 0

        if args.cmd == "inspect":
            target_path: str | None = None
            if args.path is not None:
                expanded = os.path.expanduser(args.path)
                if (
                    not os.path.exists(expanded)
                    and "/" not in args.path
                    and os.path.exists(os.path.join(client.workspaces_root, args.path))
                ):
                    target_path = os.path.abspath(os.path.join(client.workspaces_root, args.path))
                else:
                    target_path = os.path.abspath(expanded)

            if args.as_json or args.as_text:
                if target_path is None:
                    raise ValueError("cws inspect --print/--json requires a path")
                res = client.inspect_path(target_path)
                if args.as_json:
                    print(json.dumps(res, indent=2))
                else:
                    print(f"Workspace : {res['workspace']}")
                    print(f"Path      : {res['virtual_path']}")
                    print(f"Object ID : {res['object_id']}")
                    print(f"Kind      : {res['kind']}")
                    tname = res.get("type_name") or "(untyped)"
                    if tname == "file" and res.get("mime_type"):
                        print(f"Type      : file ({res['mime_type']})")
                    else:
                        print(f"Type      : {tname}")
                    print(f"Mode      : {res['mode']}  Size: {res['size']} bytes")
                    print(f"Authority : {res['write_authority']}")
                    if res.get("sidecar_path"):
                        print(f"Sidecar   : {res['sidecar_path']}")
                    if res.get("source_real_path"):
                        print(f"Source    : {res['source_real_path']}")
                    if res.get("conflict_id"):
                        print(f"CONFLICT  : {res['conflict_id']} ({res['conflict'].get('reason', '')})")
                    if res.get("relationships"):
                        print("Relations :")
                        for rel in res["relationships"]:
                            resolved = rel.get("resolved")
                            r_hint = f" -> {resolved['workspace']}:{resolved['virtual_path']}" if resolved else ""
                            print(f"  - [{rel['predicate']}] {rel['target_ref']}{r_hint}")
                return 0

            i_argv: list[str] = []
            if args.root:
                i_argv.extend(["--root", args.root])
            if target_path is not None:
                i_argv.append(target_path)
            if args.detach:
                cmd = [os.path.join(_repo_root(), "bin", "civil-workspace-inspector"), *i_argv]
                subprocess.Popen(cmd)
                return 0
            from .inspector import main as inspector_main

            return inspector_main(i_argv)

        if args.cmd == "about":
            a_argv = ["--about"]
            if args.root:
                a_argv.extend(["--root", args.root])
            if args.detach:
                cmd = [os.path.join(_repo_root(), "bin", "civil-workspace-inspector"), *a_argv]
                subprocess.Popen(cmd)
                return 0
            from .inspector import main as inspector_main

            return inspector_main(a_argv)

        if args.cmd == "convert":
            res = client.convert_path(args.path, args.target_type, rename_suffix=not args.keep_name)
            print(json.dumps(res, indent=2) if args.as_json else f"Converted to .{res['type_name']} at {res['virtual_path']}")
            return 0

        if args.cmd == "mount-map" and args.mm_cmd == "preview":
            mgr = WorkspaceManager(workspaces_root=client.workspaces_root)
            ws_dir = os.path.join(mgr.workspaces_root, args.workspace)
            with open(os.path.expanduser(args.spec_file), "rb") as fh:
                raw = fh.read()
            backing = BackingDir(ws_dir)
            try:
                store = WorkspaceStore(args.workspace, backing)
                reg = MountRegistry(
                    args.workspace,
                    backing,
                    store,
                    cross_workspace_check=mgr.check_external_authority,
                )
                preview, _ = reg.validate_and_preview(os.path.basename(args.spec_file), raw)
            finally:
                backing.close()
            print(json.dumps(preview.to_record(), indent=2))
            return 0 if preview.valid else 1

        if args.cmd == "conflicts":
            conflicts = client.list_conflicts(args.workspace)
            if args.as_json:
                print(json.dumps(conflicts, indent=2))
            elif not conflicts:
                print(f"No active conflicts in workspace '{args.workspace}'.")
            else:
                for c in conflicts:
                    print(f"[{c['conflict_id']}] {c['virtual_path']}: {c['reason']}")
            return 0

        if args.cmd == "resolve":
            strategy = "keep_workspace" if args.keep_workspace else "keep_source"
            res = client.resolve_conflict(args.workspace, args.conflict_id, strategy)
            print(json.dumps(res, indent=2) if args.as_json else f"Resolved conflict {args.conflict_id} ({strategy})")
            return 0

        if args.cmd == "install-desktop":
            res = install_desktop_integration(
                home_dir=args.home,
                enable_service=args.enable_service,
                enable_extension=args.enable_extension,
                install_templates=not args.no_templates,
            )
            print(json.dumps(res, indent=2) if args.as_json else f"Installed Civil Workspaces desktop integration into {res['home']}")
            if not args.as_json and res.get("extension_enable_note"):
                print(res["extension_enable_note"])
            return 0

        if args.cmd == "uninstall-desktop":
            res = uninstall_desktop_integration(home_dir=args.home)
            print(json.dumps(res, indent=2) if args.as_json else f"Removed {len(res['removed'])} integration item(s).")
            return 0

    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
