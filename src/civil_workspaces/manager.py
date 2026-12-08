"""Multi-workspace lifecycle manager, ~/Workspaces inotify watcher, and cross-workspace coordinator.

Zero external state files or databases: `~/Workspaces/` itself is the discovery root, and
every workspace's state lives strictly inside `~/Workspaces/<name>/System/` in Civil formats.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Callable

import pyinotify

from .backing import BackingDir, normalize_vpath
from .mounts import (
    MountSpec,
    is_mount_def_filename,
    parse_mount_raw,
    paths_overlap,
)
from .store import (
    CONFLICTS_DIR,
    MOUNTS_DIR,
    WORKSPACE_RECORD_PATH,
    WorkspaceStore,
)
from .workspace_fs import WorkspaceVFS

log = logging.getLogger(__name__)

_WS_URI_RE = re.compile(r"^ws://([^/]+)/([^/\s]+)$")


def default_workspaces_root() -> str:
    return os.path.expanduser(os.environ.get("CIVIL_WORKSPACES_ROOT", "~/Workspaces"))


def is_valid_workspace_name(name: str) -> bool:
    if not name or name in (".", ".."):
        return False
    if "/" in name or "\x00" in name:
        return False
    if name.startswith("."):
        return False
    if name.endswith(("~", ".tmp", ".swp", ".part")):
        return False
    return True


def is_civil_workspace_dir(path: str) -> bool:
    return os.path.isfile(os.path.join(path, "System", "workspace.record"))


def _read_unmounted_workspace_summary(name: str, path: str) -> dict[str, Any]:
    rec_path = os.path.join(path, "System", "workspace.record")
    meta: dict[str, Any] = {}
    try:
        with open(rec_path, "r", encoding="utf-8") as fh:
            meta = json.load(fh)
    except Exception:
        pass
    conflicts_dir = os.path.join(path, "System", "Conflicts")
    conflict_count = 0
    if os.path.isdir(conflicts_dir):
        conflict_count = sum(1 for f in os.listdir(conflicts_dir) if f.endswith(".record"))
    mounts_dir = os.path.join(path, "System", "Mounts")
    mount_count = 0
    if os.path.isdir(mounts_dir):
        mount_count = sum(1 for f in os.listdir(mounts_dir) if is_mount_def_filename(f))
    obj_count = 0
    obj_path = os.path.join(path, "System", "objects.dict")
    try:
        with open(obj_path, "r", encoding="utf-8") as fh:
            obj_count = len(json.load(fh))
    except Exception:
        pass
    return {
        "name": name,
        "workspace_id": meta.get("workspace_id", ""),
        "path": path,
        "initialized": True,
        "mounted": False,
        "auto_mount": bool(meta.get("auto_mount", True)),
        "show_system": bool(meta.get("show_system", False)),
        "conflict_count": conflict_count,
        "mount_count": mount_count,
        "object_count": obj_count,
    }


def _read_uninitialized_dir_summary(name: str, path: str) -> dict[str, Any]:
    try:
        is_empty = len(os.listdir(path)) == 0
    except OSError:
        is_empty = False
    return {
        "name": name,
        "workspace_id": "",
        "path": path,
        "initialized": False,
        "is_empty": is_empty,
        "mounted": False,
        "auto_mount": False,
        "conflict_count": 0,
        "mount_count": 0,
        "object_count": 0,
    }


class _RootDirEventHandler(pyinotify.ProcessEvent):
    def my_init(
        self,
        on_added: Callable[[str], None],
        on_removed: Callable[[str], None] | None = None,
    ) -> None:
        self._on_added = on_added
        self._on_removed = on_removed

    def process_IN_CREATE(self, event: pyinotify.Event) -> None:
        if event.dir and event.name:
            self._on_added(event.name)

    def process_IN_MOVED_TO(self, event: pyinotify.Event) -> None:
        if event.dir and event.name:
            self._on_added(event.name)

    def process_IN_DELETE(self, event: pyinotify.Event) -> None:
        if event.dir and event.name and self._on_removed:
            self._on_removed(event.name)

    def process_IN_MOVED_FROM(self, event: pyinotify.Event) -> None:
        if event.dir and event.name and self._on_removed:
            self._on_removed(event.name)


class WorkspaceManager:
    """Manages all named workspaces under `~/Workspaces/<name>`."""

    def __init__(
        self,
        workspaces_root: str | None = None,
        on_change: Callable[[], None] | None = None,
        show_system_override: bool | None = None,
    ) -> None:
        self.workspaces_root = os.path.abspath(workspaces_root or default_workspaces_root())
        os.makedirs(self.workspaces_root, exist_ok=True)
        self._on_change = on_change
        self.show_system_override = show_system_override
        self.lock = threading.RLock()
        self.active: dict[str, WorkspaceVFS] = {}  # name -> mounted WorkspaceVFS
        self._suppressed_names: set[str] = set()
        self._unmounted_by_user: set[str] = set()

        self._wm = pyinotify.WatchManager()
        self._handler = _RootDirEventHandler(
            on_added=self._on_root_dir_created,
            on_removed=self._emit_change,
        )
        self._notifier = pyinotify.ThreadedNotifier(self._wm, self._handler)
        self._notifier.daemon = True
        self._watcher_started = False

    def _emit_change(self, _ws_name: str = "") -> None:
        if self._on_change is not None:
            try:
                self._on_change()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Startup, Discovery & Root Watcher
    # ------------------------------------------------------------------

    def start(self, auto_mount: bool = True, watch_root: bool = True) -> None:
        os.makedirs(self.workspaces_root, exist_ok=True)
        if auto_mount:
            for entry in sorted(os.listdir(self.workspaces_root)):
                if not is_valid_workspace_name(entry):
                    continue
                full = os.path.join(self.workspaces_root, entry)
                if not os.path.isdir(full) or os.path.islink(full):
                    continue
                if is_civil_workspace_dir(full):
                    summary = _read_unmounted_workspace_summary(entry, full)
                    if summary.get("auto_mount", True):
                        try:
                            self.mount_workspace(entry)
                        except Exception as exc:
                            log.error("Failed to auto-mount workspace %r: %s", entry, exc)
                else:
                    # Also auto-initialize empty top-level folders created while daemon was stopped
                    try:
                        if len(os.listdir(full)) == 0:
                            self.create_workspace(entry, auto_mount=True, mount_now=True)
                    except Exception as exc:
                        log.error("Failed to auto-initialize empty folder %r: %s", entry, exc)

        if watch_root and not self._watcher_started:
            mask = (
                pyinotify.IN_CREATE
                | pyinotify.IN_MOVED_TO
                | pyinotify.IN_DELETE
                | pyinotify.IN_MOVED_FROM
            )
            self._wm.add_watch(self.workspaces_root, mask, rec=False, quiet=True)
            self._notifier.start()
            self._watcher_started = True

    def stop_all(self) -> None:
        if self._watcher_started:
            self._watcher_started = False
            try:
                self._notifier.stop()
            except Exception:
                pass
        with self.lock:
            names = list(self.active.keys())
        for name in names:
            try:
                self.unmount_workspace(name, mark_user_unmounted=False)
            except Exception as exc:
                log.warning("Error unmounting %r during shutdown: %s", name, exc)

    def _on_root_dir_created(self, name: str) -> None:
        if not is_valid_workspace_name(name):
            return
        with self.lock:
            if name in self._suppressed_names or name in self.active or name in self._unmounted_by_user:
                return
        full = os.path.join(self.workspaces_root, name)
        if not os.path.isdir(full) or os.path.islink(full):
            return

        # Brief settle window in case `mkdir` or file copy is still populating
        time.sleep(0.05)
        if not os.path.isdir(full):
            return

        if is_civil_workspace_dir(full):
            log.info("Detected existing Civil workspace %r; mounting automatically.", name)
            try:
                self.mount_workspace(name)
            except Exception as exc:
                log.error("Auto-mount failed for %r: %s", name, exc)
            return

        try:
            entries = os.listdir(full)
        except OSError:
            return
        if len(entries) == 0:
            log.info("Detected new empty directory %r in %s; initializing workspace.", name, self.workspaces_root)
            try:
                self.create_workspace(name, auto_mount=True, mount_now=True)
            except Exception as exc:
                log.error("Auto-init failed for %r: %s", name, exc)
        else:
            log.warning(
                "Directory %r in %s is non-empty and has no System/workspace.record; "
                "leaving untouched. Run `cws init %s` to adopt it as a workspace.",
                name,
                self.workspaces_root,
                name,
            )
            self._emit_change(name)

    # ------------------------------------------------------------------
    # Cross-Workspace Coordinator (Authority Guard & ws:// Resolver)
    # ------------------------------------------------------------------

    def _all_workspace_mount_specs(self) -> dict[str, list[MountSpec]]:
        result: dict[str, list[MountSpec]] = {}
        with self.lock:
            for ws_name, vfs in self.active.items():
                result[ws_name] = list(vfs.mounts.mounts.values())
        if os.path.isdir(self.workspaces_root):
            for entry in sorted(os.listdir(self.workspaces_root)):
                if entry in result or not is_valid_workspace_name(entry):
                    continue
                m_dir = os.path.join(self.workspaces_root, entry, "System", "Mounts")
                if not os.path.isdir(m_dir):
                    continue
                specs: list[MountSpec] = []
                for fname in sorted(os.listdir(m_dir)):
                    if not is_mount_def_filename(fname):
                        continue
                    try:
                        with open(os.path.join(m_dir, fname), "rb") as fh:
                            raw = fh.read()
                        specs.append(parse_mount_raw(fname, raw))
                    except Exception:
                        continue
                result[entry] = specs
        return result

    def check_external_authority(
        self, requesting_ws: str, candidate: MountSpec
    ) -> list[dict[str, Any]]:
        """Prevent two named workspaces from silently claiming competing rw write authority."""
        if candidate.adapter != "filesystem":
            return []
        overlaps: list[dict[str, Any]] = []
        all_specs = self._all_workspace_mount_specs()
        for other_ws, specs in all_specs.items():
            if other_ws == requesting_ws:
                continue
            for other in specs:
                if other.adapter != "filesystem":
                    continue
                if not paths_overlap(candidate.source_expanded, other.source_expanded):
                    continue
                both_rw = candidate.permissions == "rw" and other.permissions == "rw"
                explicit_shared = (
                    candidate.write_authority == "shared"
                    and candidate.explicit_conflict_policy
                )
                blocking = both_rw and not explicit_shared
                msg = (
                    f"Source {candidate.source_expanded!r} overlaps workspace {other_ws!r} "
                    f"mount {other.virtual!r} ({other.permissions}, authority={other.write_authority})"
                )
                if blocking:
                    msg += (
                        "; cannot silently claim competing rw write authority across workspaces "
                        "(mount as permissions: ro or declare write_authority: shared with explicit conflict_policy)"
                    )
                overlaps.append(
                    {
                        "other_workspace": other_ws,
                        "other_virtual": other.virtual,
                        "other_source": other.source_expanded,
                        "other_permissions": other.permissions,
                        "blocking": blocking,
                        "message": msg,
                    }
                )
        return overlaps

    def resolve_ws_uri(self, uri: str, current_workspace: str | None = None) -> dict[str, Any] | None:
        """Resolve `ws://<workspace>/<object_id>` or bare `<object_id>` across workspaces."""
        target = uri.strip()
        m = _WS_URI_RE.match(target)
        if m:
            ws_ref, oid = m.group(1), m.group(2)
            ws_name = current_workspace if ws_ref == "self" else ws_ref
        else:
            ws_name, oid = current_workspace, target
        if not ws_name:
            return None

        # Match by name or workspace_id
        with self.lock:
            vfs = self.active.get(ws_name)
            if vfs is None:
                for cand in self.active.values():
                    if cand.store.workspace_meta.get("workspace_id") == ws_name:
                        vfs = cand
                        break
            if vfs is not None:
                obj = vfs.store.get_by_id(oid)
                if obj:
                    return {
                        "workspace": vfs.name,
                        "object_id": oid,
                        "virtual_path": obj["virtual_path"],
                        "host_path": os.path.join(vfs.mountpoint, obj["virtual_path"].lstrip("/")),
                        "type_name": obj.get("type_name"),
                        "mounted": True,
                    }

        # Fallback: inspect unmounted workspace's System/objects.dict directly
        ws_dir = os.path.join(self.workspaces_root, ws_name)
        obj_file = os.path.join(ws_dir, "System", "objects.dict")
        if os.path.isfile(obj_file):
            try:
                with open(obj_file, "r", encoding="utf-8") as fh:
                    objects = json.load(fh)
                obj = objects.get(oid)
                if obj:
                    return {
                        "workspace": ws_name,
                        "object_id": oid,
                        "virtual_path": obj["virtual_path"],
                        "host_path": os.path.join(ws_dir, obj["virtual_path"].lstrip("/")),
                        "type_name": obj.get("type_name"),
                        "mounted": False,
                    }
            except Exception:
                pass
        return None

    # ------------------------------------------------------------------
    # Workspace CRUD & Mount Lifecycle
    # ------------------------------------------------------------------

    def list_workspaces(self) -> list[dict[str, Any]]:
        results: dict[str, dict[str, Any]] = {}
        with self.lock:
            for name, vfs in self.active.items():
                results[name] = {
                    "name": name,
                    "workspace_id": vfs.store.workspace_meta.get("workspace_id", ""),
                    "path": vfs.mountpoint,
                    "initialized": True,
                    "mounted": vfs.is_mounted,
                    "auto_mount": bool(vfs.store.workspace_meta.get("auto_mount", True)),
                    "show_system": vfs.should_show_system(),
                    "conflict_count": len(vfs.store.conflicts),
                    "mount_count": len(vfs.mounts.mounts),
                    "object_count": len(vfs.store.objects),
                }
        if os.path.isdir(self.workspaces_root):
            for entry in sorted(os.listdir(self.workspaces_root)):
                if entry in results or not is_valid_workspace_name(entry):
                    continue
                full = os.path.join(self.workspaces_root, entry)
                if not os.path.isdir(full) or os.path.islink(full):
                    continue
                if is_civil_workspace_dir(full):
                    results[entry] = _read_unmounted_workspace_summary(entry, full)
                else:
                    results[entry] = _read_uninitialized_dir_summary(entry, full)
        return [results[k] for k in sorted(results.keys())]

    def create_workspace(
        self,
        name: str,
        *,
        auto_mount: bool = True,
        mount_now: bool = True,
        adopt_non_empty: bool = False,
    ) -> dict[str, Any]:
        if not is_valid_workspace_name(name):
            raise ValueError(f"Invalid workspace name: {name!r}")
        ws_dir = os.path.join(self.workspaces_root, name)
        with self.lock:
            if name in self.active:
                return self.get_workspace_info(name)
            self._suppressed_names.add(name)
            self._unmounted_by_user.discard(name)
        try:
            if os.path.exists(ws_dir):
                if not os.path.isdir(ws_dir):
                    raise FileExistsError(f"Non-directory exists at {ws_dir}")
                existing_entries = os.listdir(ws_dir)
                if existing_entries and not is_civil_workspace_dir(ws_dir) and not adopt_non_empty:
                    raise FileExistsError(
                        f"Directory {ws_dir} is non-empty and not yet a Civil workspace; "
                        f"pass adopt_non_empty=True (`cws init {name}`) to adopt it"
                    )
            else:
                os.makedirs(ws_dir, exist_ok=True)

            # Initialize System/ files via BackingDir before mounting
            backing = BackingDir(ws_dir)
            try:
                store = WorkspaceStore(name, backing)
                store.workspace_meta["auto_mount"] = auto_mount
                store.flush_metadata()
            finally:
                backing.close()

            if mount_now:
                return self.mount_workspace(name)
            self._emit_change(name)
            return _read_unmounted_workspace_summary(name, ws_dir)
        finally:
            with self.lock:
                self._suppressed_names.discard(name)

    def mount_workspace(self, name: str) -> dict[str, Any]:
        if not is_valid_workspace_name(name):
            raise ValueError(f"Invalid workspace name: {name!r}")
        ws_dir = os.path.join(self.workspaces_root, name)
        if not os.path.isdir(ws_dir):
            raise FileNotFoundError(f"Workspace directory not found: {ws_dir}")
        with self.lock:
            if name in self.active and self.active[name].is_mounted:
                return self.get_workspace_info(name)
            self._unmounted_by_user.discard(name)
            # Open underlying backing directory fd BEFORE FUSE overmounts ws_dir!
            backing = BackingDir(ws_dir)
            try:
                vfs = WorkspaceVFS(
                    name=name,
                    mountpoint=ws_dir,
                    backing=backing,
                    cross_workspace_check=self.check_external_authority,
                    on_workspace_event=self._emit_change,
                    show_system_override=self.show_system_override,
                )
                vfs.mount()
                self.active[name] = vfs
            except BaseException:
                backing.close()
                raise
        self._emit_change(name)
        return self.get_workspace_info(name)

    def unmount_workspace(self, name: str, *, mark_user_unmounted: bool = True) -> dict[str, Any]:
        with self.lock:
            vfs = self.active.pop(name, None)
            if mark_user_unmounted:
                self._unmounted_by_user.add(name)
        if vfs is not None:
            vfs.unmount()
        self._emit_change(name)
        ws_dir = os.path.join(self.workspaces_root, name)
        if os.path.isdir(ws_dir) and is_civil_workspace_dir(ws_dir):
            return _read_unmounted_workspace_summary(name, ws_dir)
        return {"name": name, "mounted": False, "path": ws_dir}

    def delete_workspace(self, name: str, *, purge: bool = False) -> dict[str, Any]:
        if not is_valid_workspace_name(name):
            raise ValueError(f"Invalid workspace name: {name!r}")
        ws_dir = os.path.join(self.workspaces_root, name)
        if not os.path.isdir(ws_dir):
            raise FileNotFoundError(f"Workspace not found: {name}")
        self.unmount_workspace(name, mark_user_unmounted=True)

        action = "purged"
        if not purge and shutil.which("gio"):
            res = subprocess.run(
                ["gio", "trash", ws_dir],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            if res.returncode == 0:
                action = "trashed"
            else:
                shutil.rmtree(ws_dir)
        else:
            shutil.rmtree(ws_dir)

        with self.lock:
            self._unmounted_by_user.discard(name)
        self._emit_change(name)
        return {"name": name, "action": action, "path": ws_dir}

    def get_workspace_info(self, name: str) -> dict[str, Any]:
        for ws in self.list_workspaces():
            if ws["name"] == name:
                return ws
        raise FileNotFoundError(f"Workspace not found: {name}")

    def set_show_system(self, name: str, show: bool) -> dict[str, Any]:
        with self.lock:
            vfs = self.active.get(name)
        if vfs is not None:
            vfs.set_show_system(show)
            return self.get_workspace_info(name)
        ws_dir = os.path.join(self.workspaces_root, name)
        if not os.path.isdir(ws_dir):
            raise FileNotFoundError(f"Workspace not found: {name}")
        backing = BackingDir(ws_dir)
        try:
            store = WorkspaceStore(name, backing)
            store.workspace_meta["show_system"] = bool(show)
            store.flush_metadata()
        finally:
            backing.close()
        self._emit_change(name)
        return self.get_workspace_info(name)

    # ------------------------------------------------------------------
    # Path Resolution, Inspection, Type Conversion & Conflict Resolution
    # ------------------------------------------------------------------

    def split_host_path(self, host_path: str) -> tuple[str, str]:
        """Map an absolute host path inside ~/Workspaces/<name>/... -> (workspace_name, vpath)."""
        abs_p = os.path.abspath(os.path.expanduser(host_path))
        root_p = self.workspaces_root.rstrip("/")
        if abs_p == root_p or not abs_p.startswith(root_p + "/"):
            raise ValueError(f"Path {abs_p!r} is not inside {self.workspaces_root!r}")
        rel = abs_p[len(root_p) + 1 :]
        parts = rel.split("/", 1)
        ws_name = parts[0]
        vpath = normalize_vpath("/" + parts[1]) if len(parts) > 1 else "/"
        return ws_name, vpath

    def inspect_path(self, host_path: str) -> dict[str, Any]:
        ws_name, vpath = self.split_host_path(host_path)
        with self.lock:
            vfs = self.active.get(ws_name)
        if vfs is not None:
            info = vfs.inspect_vpath(vpath)
        else:
            ws_dir = os.path.join(self.workspaces_root, ws_name)
            backing = BackingDir(ws_dir)
            try:
                tmp_vfs = WorkspaceVFS(ws_name, ws_dir, backing)
                info = tmp_vfs.inspect_vpath(vpath)
            finally:
                backing.close()
        # Enrich relationships with resolved targets (including cross-workspace ws://)
        enriched_rels = []
        for rel in info.get("relationships", []):
            r_copy = dict(rel)
            target = rel.get("target_ref", "")
            r_copy["resolved"] = self.resolve_ws_uri(target, current_workspace=ws_name)
            enriched_rels.append(r_copy)
        info["relationships"] = enriched_rels
        return info

    def convert_path(self, host_path: str, target_type: str, rename_suffix: bool = True) -> dict[str, Any]:
        ws_name, vpath = self.split_host_path(host_path)
        with self.lock:
            vfs = self.active.get(ws_name)
        if vfs is not None:
            return vfs.convert_vpath_type(vpath, target_type, rename_suffix=rename_suffix)
        ws_dir = os.path.join(self.workspaces_root, ws_name)
        backing = BackingDir(ws_dir)
        try:
            tmp_vfs = WorkspaceVFS(ws_name, ws_dir, backing)
            return tmp_vfs.convert_vpath_type(vpath, target_type, rename_suffix=rename_suffix)
        finally:
            backing.close()

    def list_conflicts(self, ws_name: str) -> list[dict[str, Any]]:
        with self.lock:
            vfs = self.active.get(ws_name)
        if vfs is not None:
            return vfs.store.list_conflicts()
        ws_dir = os.path.join(self.workspaces_root, ws_name)
        cdir = os.path.join(ws_dir, "System", "Conflicts")
        out: list[dict[str, Any]] = []
        if os.path.isdir(cdir):
            for fname in sorted(os.listdir(cdir)):
                if fname.endswith(".record"):
                    try:
                        with open(os.path.join(cdir, fname), "r", encoding="utf-8") as fh:
                            out.append(json.load(fh))
                    except Exception:
                        pass
        return out

    def resolve_conflict(self, ws_name: str, conflict_id: str, strategy: str) -> dict[str, Any]:
        with self.lock:
            vfs = self.active.get(ws_name)
        if vfs is not None:
            return vfs.resolve_conflict(conflict_id, strategy)
        ws_dir = os.path.join(self.workspaces_root, ws_name)
        backing = BackingDir(ws_dir)
        try:
            tmp_vfs = WorkspaceVFS(ws_name, ws_dir, backing)
            return tmp_vfs.resolve_conflict(conflict_id, strategy)
        finally:
            backing.close()
