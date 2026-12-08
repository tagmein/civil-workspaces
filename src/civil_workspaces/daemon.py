"""Civil Workspaces per-user daemon (`civil-workspacesd`) with GLib D-Bus service."""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
from typing import Any

from gi.repository import Gio, GLib

from . import DBUS_IFACE, DBUS_NAME, DBUS_PATH
from .manager import WorkspaceManager

log = logging.getLogger(__name__)

INTROSPECTION_XML = f"""
<node>
  <interface name="{DBUS_IFACE}">
    <method name="ListWorkspaces">
      <arg type="s" name="workspaces_json" direction="out"/>
    </method>
    <method name="CreateWorkspace">
      <arg type="s" name="name" direction="in"/>
      <arg type="b" name="adopt_non_empty" direction="in"/>
      <arg type="s" name="result_json" direction="out"/>
    </method>
    <method name="MountWorkspace">
      <arg type="s" name="name" direction="in"/>
      <arg type="s" name="result_json" direction="out"/>
    </method>
    <method name="UnmountWorkspace">
      <arg type="s" name="name" direction="in"/>
      <arg type="s" name="result_json" direction="out"/>
    </method>
    <method name="DeleteWorkspace">
      <arg type="s" name="name" direction="in"/>
      <arg type="b" name="purge" direction="in"/>
      <arg type="s" name="result_json" direction="out"/>
    </method>
    <method name="InspectPath">
      <arg type="s" name="path" direction="in"/>
      <arg type="s" name="result_json" direction="out"/>
    </method>
    <method name="ConvertPath">
      <arg type="s" name="path" direction="in"/>
      <arg type="s" name="target_type" direction="in"/>
      <arg type="b" name="rename_suffix" direction="in"/>
      <arg type="s" name="result_json" direction="out"/>
    </method>
    <method name="ListConflicts">
      <arg type="s" name="workspace" direction="in"/>
      <arg type="s" name="result_json" direction="out"/>
    </method>
    <method name="ResolveConflict">
      <arg type="s" name="workspace" direction="in"/>
      <arg type="s" name="conflict_id" direction="in"/>
      <arg type="s" name="strategy" direction="in"/>
      <arg type="s" name="result_json" direction="out"/>
    </method>
    <method name="SetShowSystem">
      <arg type="s" name="name" direction="in"/>
      <arg type="b" name="show" direction="in"/>
      <arg type="s" name="result_json" direction="out"/>
    </method>
    <method name="GetWorkspacesRoot">
      <arg type="s" name="root_path" direction="out"/>
    </method>
    <signal name="WorkspacesChanged"/>
  </interface>
</node>
"""


class CivilDBusDaemon:
    """Hosts WorkspaceManager + session D-Bus service on GLib.MainLoop."""

    def __init__(
        self,
        workspaces_root: str | None = None,
        enable_dbus: bool = True,
        show_system_override: bool | None = None,
    ) -> None:
        self.enable_dbus = enable_dbus
        self.connection: Gio.DBusConnection | None = None
        self._owner_id: int | None = None
        self._reg_id: int | None = None
        self._shutting_down: bool = False
        self._exit_code: int = 0
        self.loop = GLib.MainLoop()
        self.manager = WorkspaceManager(
            workspaces_root=workspaces_root,
            on_change=self._schedule_signal,
            show_system_override=show_system_override,
        )

    def _schedule_signal(self) -> None:
        if self.connection is not None:
            GLib.idle_add(self._emit_changed_signal)

    def _emit_changed_signal(self) -> bool:
        if self.connection is not None:
            try:
                self.connection.emit_signal(
                    None, DBUS_PATH, DBUS_IFACE, "WorkspacesChanged", None
                )
            except Exception:
                pass
        return False

    def _on_bus_acquired(self, connection: Gio.DBusConnection, _name: str) -> None:
        self.connection = connection
        node_info = Gio.DBusNodeInfo.new_for_xml(INTROSPECTION_XML)
        self._reg_id = connection.register_object(
            DBUS_PATH,
            node_info.interfaces[0],
            self._handle_method_call,
            None,
            None,
        )
        log.info("Registered D-Bus service %s at %s", DBUS_NAME, DBUS_PATH)

    def _on_name_lost(self, _connection: Gio.DBusConnection | None, name: str) -> None:
        if self.enable_dbus and not self._shutting_down:
            log.warning("D-Bus name %s lost or unavailable; exiting for service restart.", name)
            self._exit_code = 1
            self.loop.quit()
        else:
            log.warning("D-Bus name %s lost or unavailable.", name)

    def _handle_method_call(
        self,
        _connection: Gio.DBusConnection,
        _sender: str,
        _object_path: str,
        _interface_name: str,
        method_name: str,
        parameters: GLib.Variant,
        invocation: Gio.DBusMethodInvocation,
    ) -> None:
        try:
            args = parameters.unpack()
            result: Any
            if method_name == "ListWorkspaces":
                result = self.manager.list_workspaces()
                invocation.return_value(GLib.Variant("(s)", (json.dumps(result),)))
            elif method_name == "GetWorkspacesRoot":
                invocation.return_value(GLib.Variant("(s)", (self.manager.workspaces_root,)))
            elif method_name == "CreateWorkspace":
                name, adopt = args
                result = self.manager.create_workspace(name, adopt_non_empty=bool(adopt))
                invocation.return_value(GLib.Variant("(s)", (json.dumps(result),)))
            elif method_name == "MountWorkspace":
                (name,) = args
                result = self.manager.mount_workspace(name)
                invocation.return_value(GLib.Variant("(s)", (json.dumps(result),)))
            elif method_name == "UnmountWorkspace":
                (name,) = args
                result = self.manager.unmount_workspace(name)
                invocation.return_value(GLib.Variant("(s)", (json.dumps(result),)))
            elif method_name == "DeleteWorkspace":
                name, purge = args
                result = self.manager.delete_workspace(name, purge=bool(purge))
                invocation.return_value(GLib.Variant("(s)", (json.dumps(result),)))
            elif method_name == "InspectPath":
                (path,) = args
                result = self.manager.inspect_path(path)
                invocation.return_value(GLib.Variant("(s)", (json.dumps(result),)))
            elif method_name == "ConvertPath":
                path, target_type, rename_suffix = args
                result = self.manager.convert_path(path, target_type, rename_suffix=bool(rename_suffix))
                invocation.return_value(GLib.Variant("(s)", (json.dumps(result),)))
            elif method_name == "ListConflicts":
                (ws_name,) = args
                result = self.manager.list_conflicts(ws_name)
                invocation.return_value(GLib.Variant("(s)", (json.dumps(result),)))
            elif method_name == "ResolveConflict":
                ws_name, cid, strategy = args
                result = self.manager.resolve_conflict(ws_name, cid, strategy)
                invocation.return_value(GLib.Variant("(s)", (json.dumps(result),)))
            elif method_name == "SetShowSystem":
                name, show = args
                result = self.manager.set_show_system(name, bool(show))
                invocation.return_value(GLib.Variant("(s)", (json.dumps(result),)))
            else:
                invocation.return_dbus_error(
                    f"{DBUS_IFACE}.UnknownMethod", f"Unknown method: {method_name}"
                )
        except Exception as exc:
            invocation.return_dbus_error(f"{DBUS_IFACE}.Error", str(exc))

    def _on_signal(self) -> bool:
        log.info("Shutting down civil-workspacesd cleanly...")
        self._shutting_down = True
        self.loop.quit()
        return GLib.SOURCE_REMOVE

    def run(self) -> int:
        self.manager.start(auto_mount=True, watch_root=True)
        if self.enable_dbus:
            try:
                self._owner_id = Gio.bus_own_name(
                    Gio.BusType.SESSION,
                    DBUS_NAME,
                    Gio.BusNameOwnerFlags.NONE,
                    self._on_bus_acquired,
                    None,
                    self._on_name_lost,
                )
            except Exception as exc:
                log.warning("Could not connect to session D-Bus: %s", exc)

        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, self._on_signal)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, self._on_signal)

        try:
            self.loop.run()
        finally:
            self.manager.stop_all()
            if self._reg_id and self.connection:
                try:
                    self.connection.unregister_object(self._reg_id)
                except Exception:
                    pass
            if self._owner_id:
                try:
                    Gio.bus_unown_name(self._owner_id)
                except Exception:
                    pass
        return self._exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Civil Workspaces FUSE3 user daemon")
    parser.add_argument(
        "--root",
        default=None,
        help="Workspaces root directory (defaults to ~/Workspaces or $CIVIL_WORKSPACES_ROOT)",
    )
    parser.add_argument("--no-dbus", action="store_true", help="Run without session D-Bus")
    parser.add_argument(
        "--show-system",
        action="store_true",
        help="Show the System folder in root listings for all mounted workspaces",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    env_show = os.environ.get("CIVIL_SHOW_SYSTEM", "").strip().lower() in ("1", "true", "yes")
    show_override = True if (args.show_system or env_show) else None
    daemon = CivilDBusDaemon(
        workspaces_root=args.root,
        enable_dbus=not args.no_dbus,
        show_system_override=show_override,
    )
    return daemon.run()


if __name__ == "__main__":
    raise SystemExit(main())
