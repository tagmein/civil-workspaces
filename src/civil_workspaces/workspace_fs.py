"""Per-workspace VFS handler connecting FUSE3 operations to BackingDir, WorkspaceStore,
MountRegistry, FilesystemAdapters, and authoritative Civil type validation."""

from __future__ import annotations

import errno
import logging
import os
import stat
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .adapters import ExternalMountWatcher, FilesystemAdapter
from .backing import BackingDir, normalize_vpath
from .fuse_ll import (
    FATTR_ATIME,
    FATTR_ATIME_NOW,
    FATTR_MODE,
    FATTR_MTIME,
    FATTR_MTIME_NOW,
    FATTR_SIZE,
    FuseAttr,
    FuseSession,
    fuse_attr_from_stat,
)
from .mounts import (
    MountRegistry,
    MountSpec,
    MountValidationError,
    is_mount_def_filename,
    is_staged_mount_filename,
)
from .store import (
    CONFLICTS_DIR,
    FUSE_ROOT_ID,
    MOUNTS_DIR,
    READONLY_SYSTEM_FILES,
    RESERVED_SYSTEM_DIRS,
    SYSTEM_DIR,
    WORKSPACE_RECORD_PATH,
    WorkspaceStore,
    sha256_bytes,
)
from .types import (
    TypedValueError,
    check_partial_write,
    convert_value,
    default_bytes_for_type,
    detect_mime_type,
    infer_type_from_filename,
    is_sidecar_filename,
    is_streaming_type,
    rename_conflicts_with_authoritative_type,
    replace_type_suffix,
    sidecar_path_for,
    validate_and_normalize,
)

log = logging.getLogger(__name__)

RENAME_NOREPLACE = 1 << 0
RENAME_EXCHANGE = 1 << 1
INSPECT_DBUS_PREVIEW_MAX = 65536


@dataclass
class OpenHandle:
    fh: int
    ino: int
    vpath: str
    object_id: str
    authoritative_type: str | None
    writable: bool
    created: bool = False
    is_mount_def: bool = False
    is_staged_mount: bool = False
    streaming: bool = False
    raw_fd: int | None = None
    dirty: bool = False
    truncated: bool = False
    write_error: int | None = None
    buf: bytearray = field(default_factory=bytearray)
    loaded: bool = False


class WorkspaceVFS:
    """Implements all FUSE operations for a single named workspace `~/Workspaces/<name>`."""

    def __init__(
        self,
        name: str,
        mountpoint: str,
        backing: BackingDir,
        cross_workspace_check: Callable[[str, MountSpec], list[dict[str, Any]]] | None = None,
        on_workspace_event: Callable[[str], None] | None = None,
        show_system_override: bool | None = None,
    ) -> None:
        self.name = name
        self.mountpoint = os.path.abspath(mountpoint)
        self.backing = backing
        self.on_workspace_event = on_workspace_event
        self.show_system_override = show_system_override
        self.lock = threading.RLock()

        self.store = WorkspaceStore(name, backing)
        self.mounts = MountRegistry(
            name, backing, self.store, cross_workspace_check=cross_workspace_check
        )
        self.adapters: dict[str, FilesystemAdapter] = {}
        self._sync_adapters()

        self.session: FuseSession | None = None
        self.watcher = ExternalMountWatcher(self._on_external_mount_event)

        self._next_fh = 1
        self._handles: dict[int, OpenHandle] = {}
        self._dir_handles: dict[int, list[tuple[int, str, int]]] = {}

    def _sync_adapters(self) -> None:
        new_map: dict[str, FilesystemAdapter] = {}
        for spec in self.mounts.mounts.values():
            if spec.adapter == "filesystem":
                existing = self.adapters.get(spec.mount_id)
                if existing and existing.root == os.path.realpath(spec.source_expanded):
                    existing.spec = spec
                    new_map[spec.mount_id] = existing
                else:
                    new_map[spec.mount_id] = FilesystemAdapter(spec)
        self.adapters = new_map

    def mount(self) -> None:
        self.session = FuseSession(
            self.mountpoint, fsname=f"civil-workspace:{self.name}", handler=self
        )
        self.session.start()
        self.watcher.start()
        self.watcher.sync_mounts(self.mounts.mounts)

    def unmount(self) -> None:
        self.watcher.stop()
        with self.lock:
            for h in list(self._handles.values()):
                if h.raw_fd is not None:
                    try:
                        os.close(h.raw_fd)
                    except OSError:
                        pass
                    h.raw_fd = None
            self._handles.clear()
        if self.session is not None:
            self.session.stop()
            self.session = None
        self.store.flush_metadata()
        self.backing.close()

    @property
    def is_mounted(self) -> bool:
        return self.session is not None and self.session.is_mounted

    def should_show_system(self) -> bool:
        if self.show_system_override is not None:
            return self.show_system_override
        return bool(self.store.workspace_meta.get("show_system", False))

    def set_show_system(self, show: bool) -> None:
        with self.lock:
            self.store.workspace_meta["show_system"] = bool(show)
            self.store.flush_metadata()
            if self.session:
                self.session.notify_inval_inode(FUSE_ROOT_ID)
                self.session.notify_inval_entry(FUSE_ROOT_ID, "System")
            if self.on_workspace_event:
                self.on_workspace_event(self.name)

    # ------------------------------------------------------------------
    # Path / Adapter Resolution Helpers
    # ------------------------------------------------------------------

    def _vpath_for_ino(self, ino: int) -> str:
        if ino == FUSE_ROOT_ID:
            return "/"
        obj = self.store.get_by_ino(ino)
        if obj is None:
            raise OSError(errno.ENOENT, f"Unknown inode {ino}")
        return obj["virtual_path"]

    def _child_vpath(self, parent_vpath: str, name: str) -> str:
        if "/" in name or name in ("", ".", ".."):
            raise OSError(errno.EINVAL, f"Invalid entry name: {name!r}")
        return f"/{name}" if parent_vpath == "/" else f"{parent_vpath}/{name}"

    def _is_mount_dir_file(self, vpath: str) -> bool:
        return os.path.dirname(vpath) == MOUNTS_DIR

    def _is_readonly_system(self, vpath: str) -> bool:
        if vpath in READONLY_SYSTEM_FILES:
            return True
        if os.path.dirname(vpath) == CONFLICTS_DIR:
            return True
        return False

    def _get_adapter(self, spec: MountSpec) -> FilesystemAdapter:
        adapter = self.adapters.get(spec.mount_id)
        if adapter is None:
            adapter = FilesystemAdapter(spec)
            self.adapters[spec.mount_id] = adapter
        return adapter

    def _stat_and_ensure_object(self, vpath: str) -> tuple[dict[str, Any], FuseAttr]:
        norm = normalize_vpath(vpath)
        if norm == "/":
            obj = self.store.get_by_path("/")
            assert obj is not None
            st = self.backing.lstat("/")
            attr = fuse_attr_from_stat(FUSE_ROOT_ID, st, mode_override=stat.S_IFDIR | 0o755)
            return obj, attr

        # 1. Check active mount match
        mounted = self.mounts.resolve(norm)
        if mounted is not None:
            spec, rel = mounted
            adapter = self._get_adapter(spec)
            if rel == "" and not adapter.exists(""):
                # Mount root when source directory hasn't been created yet
                now = time.time_ns()
                mode = stat.S_IFDIR | (0o755 if spec.permissions == "rw" else 0o555)
                obj = self.store.register_object(
                    norm,
                    kind="dir",
                    type_name=None,
                    mode=mode,
                    source_mount_id=spec.mount_id,
                    source_rel_path="",
                    write_authority=spec.write_authority,
                    mtime_ns=now,
                    persist=False,
                )
                ino = self.store.get_ino(obj["object_id"])
                return obj, FuseAttr(
                    ino=ino,
                    mode=mode,
                    nlink=2,
                    uid=os.getuid(),
                    gid=os.getgid(),
                    size=0,
                    atime_ns=now,
                    mtime_ns=now,
                    ctime_ns=now,
                )

            st = adapter.lstat(rel)
            is_dir = stat.S_ISDIR(st.st_mode)
            is_lnk = stat.S_ISLNK(st.st_mode)
            existing = self.store.get_by_path(norm)
            if existing is None:
                inferred = None if (is_dir or is_lnk) else infer_type_from_filename(os.path.basename(norm))
                tname = None if (is_dir or is_lnk) else (inferred or "file")
                mime_type = None
                digest = None
                if stat.S_ISREG(st.st_mode):
                    if tname == "file":
                        try:
                            mime_type = detect_mime_type(os.path.basename(norm), adapter.read_prefix(rel, 4096))
                        except OSError:
                            mime_type = detect_mime_type(os.path.basename(norm))
                    try:
                        digest = adapter.sha256_file(rel)
                    except OSError:
                        pass
                obj = self.store.register_object(
                    norm,
                    kind="dir" if is_dir else ("symlink" if is_lnk else ("typed" if inferred else "file")),
                    type_name=tname,
                    mime_type=mime_type,
                    mode=st.st_mode,
                    uid=st.st_uid,
                    gid=st.st_gid,
                    source_mount_id=spec.mount_id,
                    source_rel_path=rel,
                    write_authority=spec.write_authority,
                    content_sha256=digest,
                    mtime_ns=st.st_mtime_ns,
                    persist=True,
                )
            else:
                obj = existing
                obj["mode"] = st.st_mode
                obj["source_mount_id"] = spec.mount_id
                obj["source_rel_path"] = rel
            mode_override = st.st_mode
            if spec.permissions == "ro":
                mode_override = st.st_mode & ~0o222
            ino = self.store.get_ino(obj["object_id"])
            return obj, fuse_attr_from_stat(ino, st, mode_override=mode_override)

        # 2. Check literal backing file/dir
        if self.backing.exists(norm):
            st = self.backing.lstat(norm)
            is_dir = stat.S_ISDIR(st.st_mode)
            is_lnk = stat.S_ISLNK(st.st_mode)
            existing = self.store.get_by_path(norm)
            if existing is None:
                is_sys = norm == SYSTEM_DIR or norm.startswith(SYSTEM_DIR + "/")
                inferred = None if (is_dir or is_lnk) else infer_type_from_filename(os.path.basename(norm))
                tname = None if (is_dir or is_lnk) else (inferred if (inferred or is_sys) else "file")
                mime_type = None
                digest = None
                if stat.S_ISREG(st.st_mode):
                    if tname == "file":
                        try:
                            mime_type = detect_mime_type(os.path.basename(norm), self.backing.read_prefix(norm, 4096))
                        except OSError:
                            mime_type = detect_mime_type(os.path.basename(norm))
                    try:
                        digest = self.backing.sha256_file(norm)
                    except OSError:
                        pass
                obj = self.store.register_object(
                    norm,
                    kind="system" if is_sys else ("dir" if is_dir else ("symlink" if is_lnk else ("typed" if inferred else "file"))),
                    type_name=tname,
                    mime_type=mime_type,
                    mode=st.st_mode,
                    uid=st.st_uid,
                    gid=st.st_gid,
                    content_sha256=digest,
                    mtime_ns=st.st_mtime_ns,
                    persist=True,
                )
            else:
                obj = existing
                obj["mode"] = st.st_mode
            mode_override = st.st_mode
            if self._is_readonly_system(norm) and stat.S_ISREG(st.st_mode):
                mode_override = stat.S_IFREG | 0o444
            ino = self.store.get_ino(obj["object_id"])
            return obj, fuse_attr_from_stat(ino, st, mode_override=mode_override)

        # 3. Synthetic intermediate parent directory for an active mount (e.g. /foo for /foo/bar)
        if self.mounts.is_virtual_ancestor(norm):
            now = time.time_ns()
            mode = stat.S_IFDIR | 0o755
            obj = self.store.register_object(
                norm,
                kind="virtual_dir",
                type_name=None,
                mode=mode,
                mtime_ns=now,
                persist=False,
            )
            ino = self.store.get_ino(obj["object_id"])
            return obj, FuseAttr(
                ino=ino,
                mode=mode,
                nlink=2,
                uid=os.getuid(),
                gid=os.getgid(),
                size=0,
                atime_ns=now,
                mtime_ns=now,
                ctime_ns=now,
            )

        # 4. Newly created staged file handle not yet flushed to disk (e.g. System/Mounts/*.mount)
        for h in self._handles.values():
            if h.vpath == norm:
                obj = self.store.get_by_id(h.object_id)
                if obj is not None:
                    now = time.time_ns()
                    ino = self.store.get_ino(obj["object_id"])
                    return obj, FuseAttr(
                        ino=ino,
                        mode=obj.get("mode", stat.S_IFREG | 0o644),
                        nlink=1,
                        uid=os.getuid(),
                        gid=os.getgid(),
                        size=len(h.buf),
                        atime_ns=now,
                        mtime_ns=now,
                        ctime_ns=now,
                    )

        raise FileNotFoundError(errno.ENOENT, f"No such path: {norm}")

    def _pread_committed(self, vpath: str, offset: int, size: int) -> bytes:
        mounted = self.mounts.resolve(vpath)
        if mounted is not None:
            spec, rel = mounted
            return self._get_adapter(spec).pread(rel, offset, size)
        return self.backing.pread(vpath, offset, size)

    def _open_streaming_fd(self, vpath: str, writable: bool, truncate: bool = False) -> int:
        open_flags = os.O_RDWR if writable else os.O_RDONLY
        if truncate and writable:
            open_flags |= os.O_TRUNC
        mounted = self.mounts.resolve(vpath)
        if mounted is not None:
            spec, rel = mounted
            return self._get_adapter(spec).open_file_fd(rel, open_flags)
        return self.backing.open_file_fd(vpath, open_flags)

    def _read_committed_bytes(self, vpath: str) -> bytes:
        mounted = self.mounts.resolve(vpath)
        if mounted is not None:
            spec, rel = mounted
            return self._get_adapter(spec).read_bytes(rel)
        return self.backing.read_bytes(vpath)

    # ------------------------------------------------------------------
    # FUSE Operation Callbacks
    # ------------------------------------------------------------------

    def lookup(self, parent_ino: int, name: str) -> FuseAttr:
        with self.lock:
            parent_vpath = self._vpath_for_ino(parent_ino)
            child_vpath = self._child_vpath(parent_vpath, name)
            _, attr = self._stat_and_ensure_object(child_vpath)
            return attr

    def getattr(self, ino: int) -> FuseAttr:
        with self.lock:
            vpath = self._vpath_for_ino(ino)
            _, attr = self._stat_and_ensure_object(vpath)
            # If a non-streaming dirty staged handle exists on this inode, report staged length
            for h in self._handles.values():
                if h.ino == ino and h.dirty and not h.streaming:
                    attr.size = len(h.buf)
                    break
            return attr

    def setattr(
        self,
        ino: int,
        *,
        valid: int,
        fh: int | None = None,
        size: int | None = None,
        mode: int | None = None,
        uid: int | None = None,
        gid: int | None = None,
        atime_ns: int | None = None,
        mtime_ns: int | None = None,
        atime_now: bool = False,
        mtime_now: bool = False,
    ) -> FuseAttr:
        with self.lock:
            vpath = self._vpath_for_ino(ino)
            if self._is_readonly_system(vpath):
                raise OSError(errno.EACCES, "System metadata file is read-only inside mount")

            mounted = self.mounts.resolve(vpath)
            if mounted is not None and mounted[0].permissions != "rw":
                raise OSError(errno.EROFS, "Mount is read-only")

            if (valid & FATTR_MODE) and mode is not None:
                if mounted is not None:
                    self._get_adapter(mounted[0]).chmod(mounted[1], mode)
                else:
                    self.backing.chmod(vpath, mode)
                obj = self.store.get_by_ino(ino)
                if obj:
                    obj["mode"] = (obj["mode"] & ~0o7777) | stat.S_IMODE(mode)
                    self.store.flush_metadata()

            if (valid & FATTR_SIZE) and size is not None:
                handle = self._handles.get(fh) if fh is not None else None
                if handle is None:
                    # Find any open writable handle for this inode
                    for cand in self._handles.values():
                        if cand.ino == ino and cand.writable:
                            handle = cand
                            break
                if handle is not None:
                    if handle.streaming and handle.raw_fd is not None:
                        os.ftruncate(handle.raw_fd, size)
                        handle.truncated = True
                        handle.dirty = True
                    else:
                        if not handle.loaded:
                            try:
                                handle.buf = bytearray(self._read_committed_bytes(vpath))
                            except OSError:
                                handle.buf = bytearray()
                            handle.loaded = True
                        if size < len(handle.buf):
                            del handle.buf[size:]
                        elif size > len(handle.buf):
                            handle.buf.extend(b"\x00" * (size - len(handle.buf)))
                        handle.truncated = True
                        handle.dirty = True
                else:
                    # Direct truncate() syscall without open handle
                    obj = self.store.get_by_ino(ino)
                    if obj and is_streaming_type(obj.get("type_name")):
                        raw_fd = self._open_streaming_fd(vpath, writable=True, truncate=False)
                        try:
                            os.ftruncate(raw_fd, size)
                        finally:
                            os.close(raw_fd)
                    else:
                        cur = b""
                        try:
                            cur = self._read_committed_bytes(vpath)
                        except OSError:
                            pass
                        new_data = cur[:size] + (b"\x00" * max(0, size - len(cur)))
                        if obj and obj.get("type_name"):
                            try:
                                res = validate_and_normalize(obj["type_name"], new_data)
                                new_data = res.canonical_bytes
                            except TypedValueError as exc:
                                raise OSError(exc.errno_code, str(exc)) from exc
                        if mounted is not None:
                            self._get_adapter(mounted[0]).write_atomic(mounted[1], new_data)
                        else:
                            self.backing.write_atomic(vpath, new_data)

            if valid & (FATTR_ATIME | FATTR_MTIME | FATTR_ATIME_NOW | FATTR_MTIME_NOW):
                now = time.time_ns()
                _, cur_attr = self._stat_and_ensure_object(vpath)
                a_ns = now if atime_now else (atime_ns if atime_ns is not None else cur_attr.atime_ns)
                m_ns = now if mtime_now else (mtime_ns if mtime_ns is not None else cur_attr.mtime_ns)
                try:
                    if mounted is not None:
                        self._get_adapter(mounted[0]).utimens(mounted[1], (a_ns, m_ns))
                    elif self.backing.exists(vpath):
                        self.backing.utimens(vpath, (a_ns, m_ns))
                except OSError:
                    pass

            return self.getattr(ino)

    def opendir(self, ino: int) -> int:
        with self.lock:
            vpath = self._vpath_for_ino(ino)
            _, attr = self._stat_and_ensure_object(vpath)
            if not stat.S_ISDIR(attr.mode):
                raise OSError(errno.ENOTDIR, f"Not a directory: {vpath}")

            names_set: set[str] = set()
            mounted = self.mounts.resolve(vpath)
            if mounted is not None:
                spec, rel = mounted
                names_set.update(self._get_adapter(spec).listdir(rel))
            else:
                if self.backing.exists(vpath) and self.backing.is_dir(vpath):
                    names_set.update(self.backing.listdir(vpath))
                names_set.update(self.mounts.virtual_children_of(vpath))
                if vpath == "/" and not self.should_show_system():
                    names_set.discard("System")

            parent_vpath = "/" if vpath == "/" else (os.path.dirname(vpath) or "/")
            parent_obj = self.store.get_by_path(parent_vpath)
            parent_ino = self.store.get_ino(parent_obj["object_id"]) if parent_obj else FUSE_ROOT_ID

            entries: list[tuple[int, str, int]] = [
                (ino, ".", stat.S_IFDIR | 0o755),
                (parent_ino, "..", stat.S_IFDIR | 0o755),
            ]
            for name in sorted(names_set):
                child_vp = self._child_vpath(vpath, name)
                try:
                    _, cattr = self._stat_and_ensure_object(child_vp)
                    entries.append((cattr.ino, name, cattr.mode))
                except OSError:
                    continue

            fh = self._next_fh
            self._next_fh += 1
            self._dir_handles[fh] = entries
            return fh

    def readdir(self, _ino: int, fh: int) -> list[tuple[int, str, int]]:
        with self.lock:
            entries = self._dir_handles.get(fh)
            if entries is None:
                raise OSError(errno.EBADF, "Invalid directory handle")
            return entries

    def releasedir(self, fh: int) -> None:
        with self.lock:
            self._dir_handles.pop(fh, None)

    def open(self, ino: int, flags: int) -> int:
        with self.lock:
            vpath = self._vpath_for_ino(ino)
            obj, attr = self._stat_and_ensure_object(vpath)
            if stat.S_ISDIR(attr.mode):
                raise OSError(errno.EISDIR, f"Is a directory: {vpath}")

            accmode = flags & os.O_ACCMODE
            writable = accmode in (os.O_WRONLY, os.O_RDWR) or bool(flags & os.O_TRUNC)
            if writable and self._is_readonly_system(vpath):
                raise OSError(errno.EACCES, "System metadata file is read-only")

            mounted = self.mounts.resolve(vpath)
            if writable and mounted is not None and mounted[0].permissions != "rw":
                raise OSError(errno.EROFS, "Mount is read-only")

            fname = os.path.basename(vpath)
            is_mount_def = self._is_mount_dir_file(vpath) and is_mount_def_filename(fname)
            is_staged = self._is_mount_dir_file(vpath) and is_staged_mount_filename(fname)
            is_sys = vpath.startswith(SYSTEM_DIR + "/")
            tname = obj.get("type_name")
            use_streaming = (
                not is_mount_def
                and not is_staged
                and not is_sys
                and is_streaming_type(tname)
            )

            raw_fd = None
            if use_streaming:
                raw_fd = self._open_streaming_fd(
                    vpath, writable=writable, truncate=bool(flags & os.O_TRUNC)
                )

            fh = self._next_fh
            self._next_fh += 1
            handle = OpenHandle(
                fh=fh,
                ino=ino,
                vpath=vpath,
                object_id=obj["object_id"],
                authoritative_type=tname,
                writable=writable,
                is_mount_def=is_mount_def,
                is_staged_mount=is_staged,
                streaming=use_streaming,
                raw_fd=raw_fd,
                truncated=bool(flags & os.O_TRUNC),
                dirty=bool(flags & os.O_TRUNC),
            )
            if not use_streaming and (flags & os.O_TRUNC):
                handle.buf = bytearray()
                handle.loaded = True
            self._handles[fh] = handle
            return fh

    def create(self, parent_ino: int, name: str, mode: int, flags: int) -> tuple[FuseAttr, int]:
        with self.lock:
            parent_vpath = self._vpath_for_ino(parent_ino)
            vpath = self._child_vpath(parent_vpath, name)
            if self._is_readonly_system(vpath):
                raise OSError(errno.EACCES, "Cannot create read-only system file")

            mounted = self.mounts.resolve(vpath)
            if mounted is not None:
                spec, rel = mounted
                if spec.permissions != "rw":
                    raise OSError(errno.EROFS, "Mount is read-only")
                adapter = self._get_adapter(spec)
                st = adapter.create_empty(rel, mode=stat.S_IMODE(mode) or 0o644)
                inferred = infer_type_from_filename(name)
                tname = inferred or "file"
                obj = self.store.register_object(
                    vpath,
                    kind="typed" if inferred else "file",
                    type_name=tname,
                    mime_type=detect_mime_type(name) if tname == "file" else None,
                    mode=st.st_mode,
                    uid=st.st_uid,
                    gid=st.st_gid,
                    source_mount_id=spec.mount_id,
                    source_rel_path=rel,
                    write_authority=spec.write_authority,
                    content_sha256=sha256_bytes(b""),
                    mtime_ns=st.st_mtime_ns,
                    persist=True,
                )
                ino = self.store.get_ino(obj["object_id"])
                attr = fuse_attr_from_stat(ino, st)
            else:
                is_mount_def = self._is_mount_dir_file(vpath) and is_mount_def_filename(name)
                is_staged = self._is_mount_dir_file(vpath) and is_staged_mount_filename(name)
                # Ensure parent dir exists in backing (e.g. if creating inside virtual dir)
                if not self.backing.exists(parent_vpath):
                    self.backing.ensure_dir(parent_vpath, 0o755)
                if is_mount_def:
                    # Do NOT create invalid empty mount file on disk until validated on flush!
                    now = time.time_ns()
                    fmode = stat.S_IFREG | (stat.S_IMODE(mode) or 0o644)
                    obj = self.store.register_object(
                        vpath,
                        kind="system",
                        type_name="record" if name.endswith(".record") else ("dict" if name.endswith(".dict") else None),
                        mode=fmode,
                        mtime_ns=now,
                        persist=False,
                    )
                    ino = self.store.get_ino(obj["object_id"])
                    attr = FuseAttr(
                        ino=ino,
                        mode=fmode,
                        nlink=1,
                        uid=os.getuid(),
                        gid=os.getgid(),
                        size=0,
                        atime_ns=now,
                        mtime_ns=now,
                        ctime_ns=now,
                    )
                else:
                    st = self.backing.create_empty(vpath, mode=stat.S_IMODE(mode) or 0o644)
                    inferred = infer_type_from_filename(name)
                    is_sys = vpath.startswith(SYSTEM_DIR + "/")
                    tname = inferred if (inferred or is_sys) else "file"
                    obj = self.store.register_object(
                        vpath,
                        kind="system" if is_sys else ("typed" if inferred else "file"),
                        type_name=tname,
                        mime_type=detect_mime_type(name) if tname == "file" else None,
                        mode=st.st_mode,
                        uid=st.st_uid,
                        gid=st.st_gid,
                        content_sha256=sha256_bytes(b""),
                        mtime_ns=st.st_mtime_ns,
                        persist=True,
                    )
                    ino = self.store.get_ino(obj["object_id"])
                    attr = fuse_attr_from_stat(ino, st)

            is_mount_def_f = self._is_mount_dir_file(vpath) and is_mount_def_filename(name)
            is_staged_f = self._is_mount_dir_file(vpath) and is_staged_mount_filename(name)
            is_sys_f = vpath.startswith(SYSTEM_DIR + "/")
            tname_final = obj.get("type_name")
            use_streaming = (
                not is_mount_def_f
                and not is_staged_f
                and not is_sys_f
                and is_streaming_type(tname_final)
            )
            raw_fd = self._open_streaming_fd(vpath, writable=True, truncate=False) if use_streaming else None

            fh = self._next_fh
            self._next_fh += 1
            handle = OpenHandle(
                fh=fh,
                ino=attr.ino,
                vpath=vpath,
                object_id=obj["object_id"],
                authoritative_type=tname_final,
                writable=True,
                created=True,
                is_mount_def=is_mount_def_f,
                is_staged_mount=is_staged_f,
                streaming=use_streaming,
                raw_fd=raw_fd,
                loaded=True,
                buf=bytearray(),
            )
            self._handles[fh] = handle
            return attr, fh

    def read(self, ino: int, fh: int, offset: int, size: int) -> bytes:
        with self.lock:
            handle = self._handles.get(fh)
            if handle is not None:
                if handle.streaming and handle.raw_fd is not None:
                    return os.pread(handle.raw_fd, size, offset)
                if handle.dirty:
                    return bytes(handle.buf[offset : offset + size])
            vpath = handle.vpath if handle is not None else self._vpath_for_ino(ino)
            return self._pread_committed(vpath, offset, size)

    def write(self, ino: int, fh: int, offset: int, data: bytes) -> int:
        with self.lock:
            handle = self._handles.get(fh)
            if handle is None:
                raise OSError(errno.EBADF, "Invalid file handle")
            if not handle.writable:
                raise OSError(errno.EACCES, "Handle not open for writing")

            if handle.streaming and handle.raw_fd is not None:
                view = memoryview(data)
                written = 0
                while written < len(view):
                    n = os.pwrite(handle.raw_fd, view[written:], offset + written)
                    if n <= 0:
                        raise OSError(errno.EIO, "Short streaming write")
                    written += n
                handle.dirty = True
                handle.write_error = None
                return written

            if not handle.loaded:
                try:
                    handle.buf = bytearray(self._read_committed_bytes(handle.vpath))
                except OSError:
                    handle.buf = bytearray()
                handle.loaded = True

            # Stage into a candidate buffer first so invalid scalar writes leave handle clean
            cand = bytearray(handle.buf)
            end = offset + len(data)
            if end > len(cand):
                cand.extend(b"\x00" * (end - len(cand)))
            cand[offset:end] = data

            if handle.authoritative_type and not handle.is_mount_def and not handle.is_staged_mount:
                try:
                    check_partial_write(handle.authoritative_type, bytes(cand))
                except TypedValueError as exc:
                    handle.write_error = exc.errno_code
                    raise OSError(exc.errno_code, str(exc)) from exc

            handle.buf = cand
            handle.dirty = True
            handle.write_error = None
            return len(data)

    def _commit_handle(self, handle: OpenHandle) -> None:
        if handle.streaming:
            if handle.raw_fd is not None and (handle.dirty or handle.created):
                try:
                    os.fsync(handle.raw_fd)
                except OSError:
                    pass
                st = os.fstat(handle.raw_fd)
                mounted = self.mounts.resolve(handle.vpath)
                digest: str | None = None
                mime: str | None = None
                if mounted is not None:
                    spec, rel = mounted
                    adapter = self._get_adapter(spec)
                    try:
                        digest = adapter.sha256_file(rel)
                        if digest is not None:
                            adapter.mark_self_write(adapter.resolve_real_path(rel), digest)
                    except OSError:
                        pass
                    if handle.authoritative_type == "file":
                        try:
                            mime = detect_mime_type(os.path.basename(handle.vpath), os.pread(handle.raw_fd, 4096, 0))
                        except OSError:
                            pass
                else:
                    try:
                        digest = self.backing.sha256_file(handle.vpath)
                    except OSError:
                        pass
                    if handle.authoritative_type == "file":
                        try:
                            mime = detect_mime_type(os.path.basename(handle.vpath), os.pread(handle.raw_fd, 4096, 0))
                        except OSError:
                            pass
                self.store.update_object_stream_meta(
                    handle.object_id,
                    size=st.st_size,
                    mtime_ns=st.st_mtime_ns,
                    mode=st.st_mode,
                    sha256_hex=digest,
                    mime_type=mime,
                    persist=True,
                )
                handle.dirty = False
                handle.created = False
            return
        if handle.write_error is not None:
            # Do not overwrite committed file after a failed write
            err = handle.write_error
            if handle.created and not handle.dirty:
                self._cleanup_aborted_create(handle)
            raise OSError(err, "Write failed validation")

        if not handle.dirty:
            if handle.created and handle.authoritative_type and not handle.is_mount_def and not handle.is_staged_mount:
                # Pure `touch foo.i32`: commit canonical default so committed file is always valid
                default_bytes = default_bytes_for_type(handle.authoritative_type)
                res = validate_and_normalize(handle.authoritative_type, default_bytes)
                self._write_committed(handle.vpath, handle.object_id, res.canonical_bytes, res.value)
                handle.created = False
            return

        raw = bytes(handle.buf)
        fname = os.path.basename(handle.vpath)

        # 1. Staged mount preview (`System/Mounts/*.staged`)
        if handle.is_staged_mount:
            self.backing.write_atomic(handle.vpath, raw, mode=0o644)
            self.mounts.stage_preview(fname, raw)
            handle.dirty = False
            handle.created = False
            return

        # 2. Live mount definition (`System/Mounts/*.record` / `*.mount` / `*.dict`)
        if handle.is_mount_def:
            try:
                spec = self.mounts.apply_mount_definition(fname, raw)
            except MountValidationError as exc:
                if handle.created and not self.backing.exists(handle.vpath):
                    self.store.remove_object(handle.vpath, persist=False)
                raise OSError(exc.errno_code, str(exc)) from exc
            self.backing.write_atomic(handle.vpath, raw, mode=0o644)
            self._sync_adapters()
            self.watcher.sync_mounts(self.mounts.mounts)
            st = self.backing.lstat(handle.vpath)
            self.store.register_object(
                handle.vpath,
                kind="system",
                type_name=handle.authoritative_type,
                mode=st.st_mode,
                content_sha256=sha256_bytes(raw),
                mtime_ns=st.st_mtime_ns,
                persist=True,
            )
            handle.dirty = False
            handle.created = False
            if self.session:
                self.session.notify_inval_inode(FUSE_ROOT_ID)
            if self.on_workspace_event:
                self.on_workspace_event(self.name)
            return

        # 3. `System/workspace.record`
        if handle.vpath == WORKSPACE_RECORD_PATH:
            try:
                res = validate_and_normalize("record", raw)
            except TypedValueError as exc:
                raise OSError(exc.errno_code, str(exc)) from exc
            self.store.workspace_meta.update(res.value)
            self.store.workspace_meta["name"] = self.name
            self.store.flush_metadata()
            handle.dirty = False
            if self.session:
                self.session.notify_inval_inode(FUSE_ROOT_ID)
                self.session.notify_inval_entry(FUSE_ROOT_ID, "System")
            if self.on_workspace_event:
                self.on_workspace_event(self.name)
            return

        # 4. Typed or ordinary file (either backing-owned or source-mounted)
        parsed_val: Any = None
        commit_bytes = raw
        if handle.authoritative_type:
            try:
                res = validate_and_normalize(handle.authoritative_type, raw)
            except TypedValueError as exc:
                if handle.created:
                    self._cleanup_aborted_create(handle)
                raise OSError(exc.errno_code, str(exc)) from exc
            commit_bytes = res.canonical_bytes
            parsed_val = res.value

        self._write_committed(handle.vpath, handle.object_id, commit_bytes, parsed_val)
        handle.buf = bytearray(commit_bytes)
        handle.dirty = False
        handle.created = False

    def _cleanup_aborted_create(self, handle: OpenHandle) -> None:
        mounted = self.mounts.resolve(handle.vpath)
        try:
            if mounted is not None:
                self._get_adapter(mounted[0]).unlink(mounted[1])
            elif self.backing.exists(handle.vpath):
                self.backing.unlink(handle.vpath)
        except OSError:
            pass
        self.store.remove_object(handle.vpath, persist=True)

    def _write_committed(
        self, vpath: str, object_id: str, data: bytes, parsed_value: Any
    ) -> None:
        mounted = self.mounts.resolve(vpath)
        if mounted is not None:
            spec, rel = mounted
            adapter = self._get_adapter(spec)
            obj = self.store.get_by_id(object_id)
            # Check for un-synced external drift before writing
            if obj and adapter.exists(rel) and obj.get("last_sync_sha256"):
                try:
                    ext_bytes = adapter.read_bytes(rel)
                    ext_digest = sha256_bytes(ext_bytes)
                    if ext_digest != obj["last_sync_sha256"]:
                        if spec.conflict_policy == "fail_on_conflict":
                            self.store.record_conflict(
                                object_id=object_id,
                                virtual_path=vpath,
                                reason="Competing external modification detected on backing source",
                                workspace_value=data,
                                external_value=ext_bytes,
                                source_path=adapter.resolve_real_path(rel),
                            )
                            raise OSError(
                                errno.EBUSY,
                                "External source modified; conflict recorded in System/Conflicts/",
                            )
                        if spec.conflict_policy == "keep_both":
                            ts = int(time.time())
                            conflict_rel = f"{rel}.conflict-{ts}"
                            adapter.write_atomic(conflict_rel, ext_bytes)
                            self.store.record_conflict(
                                object_id=object_id,
                                virtual_path=vpath,
                                reason="Competing external modification kept as conflict copy",
                                workspace_value=data,
                                external_value=ext_bytes,
                                source_path=adapter.resolve_real_path(rel),
                            )
                        elif spec.conflict_policy == "source_wins":
                            self.store.update_object_content_meta(
                                object_id, raw_bytes=ext_bytes, persist=True
                            )
                            return
                except OSError as exc:
                    if exc.errno == errno.EBUSY:
                        raise
            st = adapter.write_atomic(rel, data)
            self.store.update_object_content_meta(
                object_id,
                raw_bytes=data,
                parsed_value=parsed_value,
                mtime_ns=st.st_mtime_ns,
                mode=st.st_mode,
                clear_conflict=True,
                persist=True,
            )
        else:
            st = self.backing.write_atomic(vpath, data)
            self.store.update_object_content_meta(
                object_id,
                raw_bytes=data,
                parsed_value=parsed_value,
                mtime_ns=st.st_mtime_ns,
                mode=st.st_mode,
                clear_conflict=True,
                persist=True,
            )

    def flush(self, _ino: int, fh: int) -> None:
        with self.lock:
            handle = self._handles.get(fh)
            if handle is not None:
                self._commit_handle(handle)

    def release(self, _ino: int, fh: int) -> None:
        with self.lock:
            handle = self._handles.pop(fh, None)
            if handle is not None:
                try:
                    if handle.dirty or handle.created:
                        try:
                            self._commit_handle(handle)
                        except OSError:
                            # release() cannot propagate errno to userspace; flush() already did
                            pass
                finally:
                    if handle.raw_fd is not None:
                        try:
                            os.close(handle.raw_fd)
                        except OSError:
                            pass
                        handle.raw_fd = None

    def mkdir(self, parent_ino: int, name: str, mode: int) -> FuseAttr:
        with self.lock:
            parent_vpath = self._vpath_for_ino(parent_ino)
            vpath = self._child_vpath(parent_vpath, name)
            mounted = self.mounts.resolve(vpath)
            if mounted is not None:
                spec, rel = mounted
                st = self._get_adapter(spec).mkdir(rel, mode=stat.S_IMODE(mode) or 0o755)
                obj = self.store.register_object(
                    vpath,
                    kind="dir",
                    type_name=None,
                    mode=st.st_mode,
                    source_mount_id=spec.mount_id,
                    source_rel_path=rel,
                    write_authority=spec.write_authority,
                    mtime_ns=st.st_mtime_ns,
                    persist=True,
                )
            else:
                if not self.backing.exists(parent_vpath):
                    self.backing.ensure_dir(parent_vpath, 0o755)
                st = self.backing.mkdir(vpath, mode=stat.S_IMODE(mode) or 0o755)
                obj = self.store.register_object(
                    vpath,
                    kind="dir",
                    type_name=None,
                    mode=st.st_mode,
                    mtime_ns=st.st_mtime_ns,
                    persist=True,
                )
            ino = self.store.get_ino(obj["object_id"])
            return fuse_attr_from_stat(ino, st)

    def unlink(self, parent_ino: int, name: str) -> None:
        with self.lock:
            parent_vpath = self._vpath_for_ino(parent_ino)
            vpath = self._child_vpath(parent_vpath, name)
            if self._is_readonly_system(vpath) or vpath == WORKSPACE_RECORD_PATH:
                raise OSError(errno.EACCES, "Cannot delete protected system file")

            if self._is_mount_dir_file(vpath) and is_mount_def_filename(name):
                try:
                    self.mounts.remove_mount_definition(name)
                except MountValidationError as exc:
                    raise OSError(exc.errno_code, str(exc)) from exc
                self._sync_adapters()
                self.watcher.sync_mounts(self.mounts.mounts)
                if self.backing.exists(vpath):
                    self.backing.unlink(vpath)
                self.store.remove_object(vpath, persist=True)
                if self.on_workspace_event:
                    self.on_workspace_event(self.name)
                return

            mounted = self.mounts.resolve(vpath)
            if mounted is not None:
                spec, rel = mounted
                self._get_adapter(spec).unlink(rel)
                self.store.remove_object(vpath, persist=True)
            else:
                self.backing.unlink(vpath)
                self.store.remove_object(vpath, persist=True)

    def rmdir(self, parent_ino: int, name: str) -> None:
        with self.lock:
            parent_vpath = self._vpath_for_ino(parent_ino)
            vpath = self._child_vpath(parent_vpath, name)
            if vpath in RESERVED_SYSTEM_DIRS:
                raise OSError(errno.EACCES, "Cannot remove System directory")
            if self.mounts.is_virtual_ancestor(vpath) or (
                self.mounts.resolve(vpath) is not None and self.mounts.resolve(vpath)[1] == ""
            ):
                raise OSError(errno.EBUSY, "Directory is an active mount point")

            mounted = self.mounts.resolve(vpath)
            if mounted is not None:
                spec, rel = mounted
                self._get_adapter(spec).rmdir(rel)
                self.store.remove_object(vpath, persist=True)
            else:
                self.backing.rmdir(vpath)
                self.store.remove_object(vpath, persist=True)

    def rename(
        self,
        old_parent_ino: int,
        old_name: str,
        new_parent_ino: int,
        new_name: str,
        flags: int = 0,
    ) -> None:
        with self.lock:
            if flags & RENAME_EXCHANGE:
                raise OSError(errno.EOPNOTSUPP, "RENAME_EXCHANGE not supported")

            old_parent = self._vpath_for_ino(old_parent_ino)
            new_parent = self._vpath_for_ino(new_parent_ino)
            old_vpath = self._child_vpath(old_parent, old_name)
            new_vpath = self._child_vpath(new_parent, new_name)

            if old_vpath in RESERVED_SYSTEM_DIRS or self._is_readonly_system(old_vpath):
                raise OSError(errno.EACCES, "Cannot rename protected system path")
            if self._is_readonly_system(new_vpath):
                raise OSError(errno.EACCES, "Cannot overwrite protected system path")

            src_obj, src_attr = self._stat_and_ensure_object(old_vpath)
            dst_obj = None
            try:
                dst_obj, _ = self._stat_and_ensure_object(new_vpath)
            except FileNotFoundError:
                dst_obj = None

            if dst_obj is not None and (flags & RENAME_NOREPLACE):
                raise OSError(errno.EEXIST, f"Destination exists: {new_vpath}")

            # Case A: Editor atomic-save overwriting an existing file (e.g. .tmp -> four.i32)
            # Preserves target's stable object_id, inode, authoritative type, and relationships!
            is_temp_src = old_name.startswith(".") or old_name.endswith(("~", ".tmp", ".swp"))
            if (
                dst_obj is not None
                and stat.S_ISREG(src_attr.mode)
                and dst_obj.get("kind") in ("typed", "file", "system")
                and src_obj.get("type_name") in (None, "file")
                and is_temp_src
            ):
                dst_tname = dst_obj.get("type_name")
                if is_streaming_type(dst_tname) and not (
                    self._is_mount_dir_file(new_vpath) and is_mount_def_filename(new_name)
                ):
                    # Stream-friendly atomic replace without loading huge files into RAM
                    old_m = self.mounts.resolve(old_vpath)
                    new_m = self.mounts.resolve(new_vpath)
                    if old_m is None and new_m is None:
                        self.backing.rename(old_vpath, new_vpath)
                        st = self.backing.lstat(new_vpath)
                        self.store.remove_object(old_vpath, persist=False)
                        self.store.update_object_stream_meta(
                            dst_obj["object_id"],
                            size=st.st_size,
                            mtime_ns=st.st_mtime_ns,
                            mode=st.st_mode,
                            sha256_hex=self.backing.sha256_file(new_vpath),
                            persist=True,
                        )
                        return
                raw = self._read_committed_bytes(old_vpath)
                if self._is_mount_dir_file(new_vpath) and is_mount_def_filename(new_name):
                    try:
                        self.mounts.apply_mount_definition(new_name, raw)
                    except MountValidationError as exc:
                        raise OSError(exc.errno_code, str(exc)) from exc
                    self._sync_adapters()
                    self.watcher.sync_mounts(self.mounts.mounts)
                parsed_val = None
                commit_bytes = raw
                if dst_tname and not is_streaming_type(dst_tname):
                    try:
                        res = validate_and_normalize(dst_tname, raw)
                    except TypedValueError as exc:
                        raise OSError(exc.errno_code, str(exc)) from exc
                    commit_bytes = res.canonical_bytes
                    parsed_val = res.value
                self._write_committed(new_vpath, dst_obj["object_id"], commit_bytes, parsed_val)
                # Remove temporary source file
                old_mounted = self.mounts.resolve(old_vpath)
                if old_mounted is not None:
                    self._get_adapter(old_mounted[0]).unlink(old_mounted[1])
                else:
                    self.backing.unlink(old_vpath)
                self.store.remove_object(old_vpath, persist=True)
                return

            # Case B: Normal rename/move — enforce authoritative type policy
            if rename_conflicts_with_authoritative_type(src_obj.get("type_name"), new_name):
                raise OSError(
                    errno.EINVAL,
                    f"Cannot silently reinterpret .{src_obj['type_name']} as {new_name!r}; "
                    f"use explicit conversion (`cws convert`)",
                )

            old_mounted = self.mounts.resolve(old_vpath)
            new_mounted = self.mounts.resolve(new_vpath)

            if old_mounted is not None and new_mounted is not None and old_mounted[0].mount_id == new_mounted[0].mount_id:
                spec = old_mounted[0]
                if spec.on_rename == "detach":
                    raw = self._get_adapter(spec).read_bytes(old_mounted[1])
                    self.backing.write_atomic(new_vpath, raw, mode=src_attr.mode)
                    self.store.move_object_path(old_vpath, new_vpath, persist=False)
                    moved = self.store.get_by_path(new_vpath)
                    if moved:
                        moved["source_mount_id"] = None
                        moved["source_rel_path"] = None
                    self.store.flush_metadata()
                    return
                self._get_adapter(spec).rename(old_mounted[1], new_mounted[1])
                if dst_obj is not None and dst_obj["object_id"] != src_obj["object_id"]:
                    self.store.remove_object(new_vpath, persist=False)
                self.store.move_object_path(old_vpath, new_vpath, persist=False)
                moved = self.store.get_by_path(new_vpath)
                if moved:
                    moved["source_rel_path"] = new_mounted[1]
                self._comove_sidecar(old_vpath, new_vpath, adapter=self._get_adapter(spec), spec=spec)
                self.store.flush_metadata()
                return

            if old_mounted is None and new_mounted is None:
                if not self.backing.exists(new_parent):
                    self.backing.ensure_dir(new_parent, 0o755)
                if dst_obj is not None and dst_obj["object_id"] != src_obj["object_id"]:
                    self.store.remove_object(new_vpath, persist=False)
                self.backing.rename(old_vpath, new_vpath)
                self.store.move_object_path(old_vpath, new_vpath, persist=False)
                self._comove_sidecar(old_vpath, new_vpath)
                self.store.flush_metadata()
                # Keep System/Mounts registry synced if renaming inside System/Mounts
                if old_parent == MOUNTS_DIR or new_parent == MOUNTS_DIR:
                    self.mounts.load_all()
                    self._sync_adapters()
                    self.watcher.sync_mounts(self.mounts.mounts)
                return

            # Cross-mount move -> EXDEV so `mv` falls back to copy+unlink cleanly
            raise OSError(errno.EXDEV, "Cross-adapter rename; copy and remove instead")

    def _comove_sidecar(
        self,
        old_vpath: str,
        new_vpath: str,
        adapter: FilesystemAdapter | None = None,
        spec: MountSpec | None = None,
    ) -> None:
        """If `foo.txt` has a companion `foo.txt.cws.dict`, move/rename it alongside `foo.txt`."""
        if is_sidecar_filename(os.path.basename(old_vpath)):
            return
        old_sc = sidecar_path_for(old_vpath)
        new_sc = sidecar_path_for(new_vpath)
        try:
            if adapter is not None and spec is not None:
                old_rel = old_sc[len(spec.virtual) :].lstrip("/")
                new_rel = new_sc[len(spec.virtual) :].lstrip("/")
                if adapter.exists(old_rel):
                    adapter.rename(old_rel, new_rel)
                    self.store.move_object_path(old_sc, new_sc, persist=False)
                    sc_obj = self.store.get_by_path(new_sc)
                    if sc_obj:
                        sc_obj["source_rel_path"] = new_rel
            else:
                if self.backing.exists(old_sc):
                    self.backing.rename(old_sc, new_sc)
                    self.store.move_object_path(old_sc, new_sc, persist=False)
            moved_target = self.store.get_by_path(new_vpath)
            moved_sc = self.store.get_by_path(new_sc)
            if moved_target and moved_sc:
                moved_target["sidecar_path"] = new_sc
                moved_sc["sidecar_for"] = moved_target["object_id"]
        except OSError:
            pass

    def symlink(self, parent_ino: int, name: str, target: str) -> FuseAttr:
        with self.lock:
            parent_vpath = self._vpath_for_ino(parent_ino)
            vpath = self._child_vpath(parent_vpath, name)
            mounted = self.mounts.resolve(vpath)
            if mounted is not None:
                spec, rel = mounted
                st = self._get_adapter(spec).symlink(rel, target)
                obj = self.store.register_object(
                    vpath,
                    kind="symlink",
                    type_name=None,
                    mode=st.st_mode,
                    source_mount_id=spec.mount_id,
                    source_rel_path=rel,
                    mtime_ns=st.st_mtime_ns,
                    persist=True,
                )
            else:
                st = self.backing.symlink(vpath, target)
                obj = self.store.register_object(
                    vpath,
                    kind="symlink",
                    type_name=None,
                    mode=st.st_mode,
                    mtime_ns=st.st_mtime_ns,
                    persist=True,
                )
            return fuse_attr_from_stat(self.store.get_ino(obj["object_id"]), st)

    def readlink(self, ino: int) -> str:
        with self.lock:
            vpath = self._vpath_for_ino(ino)
            mounted = self.mounts.resolve(vpath)
            if mounted is not None:
                return self._get_adapter(mounted[0]).readlink(mounted[1])
            return self.backing.readlink(vpath)

    def access(self, ino: int, mask: int) -> None:
        with self.lock:
            attr = self.getattr(ino)
            if (mask & os.W_OK) and not (attr.mode & 0o222):
                raise OSError(errno.EACCES, "Write permission denied")
            if (mask & os.X_OK) and not (attr.mode & 0o111):
                raise OSError(errno.EACCES, "Execute permission denied")

    def statfs(self) -> os.statvfs_result:
        return os.fstatvfs(self.backing.root_fd)

    def _xattrs_for(self, ino: int) -> dict[str, bytes]:
        obj = self.store.get_by_ino(ino)
        if obj is None:
            return {}
        attrs: dict[str, bytes] = {
            "user.civil.workspace": self.name.encode("utf-8"),
            "user.civil.object_id": obj["object_id"].encode("utf-8"),
            "user.civil.authority": str(obj.get("write_authority", "workspace")).encode("utf-8"),
        }
        if obj.get("type_name"):
            attrs["user.civil.type"] = str(obj["type_name"]).encode("utf-8")
        if obj.get("mime_type"):
            attrs["user.civil.mime_type"] = str(obj["mime_type"]).encode("utf-8")
        if obj.get("sidecar_path"):
            attrs["user.civil.sidecar"] = str(obj["sidecar_path"]).encode("utf-8")
        if obj.get("source_mount_id"):
            mounted = self.mounts.resolve(obj["virtual_path"])
            if mounted is not None:
                real_p = self._get_adapter(mounted[0]).resolve_real_path(mounted[1])
                attrs["user.civil.source_path"] = real_p.encode("utf-8")
        if obj.get("conflict_id"):
            attrs["user.civil.conflict"] = str(obj["conflict_id"]).encode("utf-8")
        return attrs

    def getxattr(self, ino: int, name: str) -> bytes:
        with self.lock:
            attrs = self._xattrs_for(ino)
            if name not in attrs:
                raise OSError(errno.ENODATA, f"No such xattr: {name}")
            return attrs[name]

    def listxattr(self, ino: int) -> list[str]:
        with self.lock:
            return sorted(self._xattrs_for(ino).keys())

    # ------------------------------------------------------------------
    # Explicit Type Conversion, Inspection & Conflict Resolution APIs
    # ------------------------------------------------------------------

    def inspect_vpath(self, vpath: str) -> dict[str, Any]:
        with self.lock:
            norm = normalize_vpath(vpath)
            obj, attr = self._stat_and_ensure_object(norm)
            content_preview = None
            content_truncated = False
            if stat.S_ISREG(attr.mode):
                try:
                    raw = self._pread_committed(norm, 0, INSPECT_DBUS_PREVIEW_MAX + 1)
                    content_truncated = len(raw) > INSPECT_DBUS_PREVIEW_MAX
                    content_preview = raw[:INSPECT_DBUS_PREVIEW_MAX].decode("utf-8", errors="replace")
                except OSError:
                    pass
            source_real = None
            mounted = self.mounts.resolve(norm)
            if mounted is not None:
                source_real = self._get_adapter(mounted[0]).resolve_real_path(mounted[1])

            sc_path = obj.get("sidecar_path")
            if not sc_path and not is_sidecar_filename(os.path.basename(norm)):
                cand_sc = sidecar_path_for(norm)
                if self.store.get_by_path(cand_sc) or self.backing.exists(cand_sc):
                    sc_path = cand_sc
            sc_content = None
            if sc_path:
                try:
                    sc_content = self._pread_committed(sc_path, 0, INSPECT_DBUS_PREVIEW_MAX).decode(
                        "utf-8", errors="replace"
                    )
                except OSError:
                    pass

            is_ro = self._is_readonly_system(norm) or (
                mounted is not None and mounted[0].permissions != "rw"
            )
            return {
                "workspace": self.name,
                "virtual_path": norm,
                "object_id": obj["object_id"],
                "ino": attr.ino,
                "kind": obj["kind"],
                "type_name": obj.get("type_name"),
                "mime_type": obj.get("mime_type"),
                "mode": oct(stat.S_IMODE(attr.mode)),
                "size": attr.size,
                "is_readonly": is_ro,
                "write_authority": obj.get("write_authority", "workspace"),
                "source_mount_id": obj.get("source_mount_id"),
                "source_real_path": source_real,
                "sidecar_path": sc_path,
                "sidecar_for": obj.get("sidecar_for"),
                "sidecar_content": sc_content,
                "conflict_id": obj.get("conflict_id"),
                "conflict": self.store.conflicts.get(obj["conflict_id"]) if obj.get("conflict_id") else None,
                "relationships": self.store.get_relationships_for(obj["object_id"]),
                "content": content_preview,
                "content_truncated": content_truncated,
            }

    def convert_vpath_type(self, vpath: str, target_type: str, rename_suffix: bool = True) -> dict[str, Any]:
        with self.lock:
            norm = normalize_vpath(vpath)
            obj, attr = self._stat_and_ensure_object(norm)
            if not stat.S_ISREG(attr.mode):
                raise OSError(errno.EINVAL, "Only regular files can be converted")
            raw = self._read_committed_bytes(norm)
            src_type = obj.get("type_name") or "str"
            res = convert_value(src_type, target_type, raw)

            old_type = obj.get("type_name")
            obj["type_name"] = target_type
            obj["kind"] = "typed"
            new_vpath = norm
            if rename_suffix:
                parent = os.path.dirname(norm) or "/"
                new_fname = replace_type_suffix(os.path.basename(norm), old_type, target_type)
                new_vpath = self._child_vpath(parent, new_fname)

            if new_vpath != norm:
                mounted = self.mounts.resolve(norm)
                if mounted is not None:
                    spec, rel = mounted
                    new_rel = new_vpath[len(spec.virtual) :].lstrip("/")
                    self._get_adapter(spec).rename(rel, new_rel)
                    obj["source_rel_path"] = new_rel
                else:
                    self.backing.rename(norm, new_vpath)
                self.store.move_object_path(norm, new_vpath, persist=False)

            self._write_committed(new_vpath, obj["object_id"], res.canonical_bytes, res.value)
            if self.session:
                self.session.notify_inval_inode(self.store.get_ino(obj["object_id"]))
            return self.inspect_vpath(new_vpath)

    def resolve_conflict(self, conflict_id: str, strategy: str) -> dict[str, Any]:
        with self.lock:
            rec = self.store.conflicts.get(conflict_id)
            if not rec:
                raise KeyError(f"Unknown conflict_id: {conflict_id}")
            vpath = rec["virtual_path"]
            oid = rec["object_id"]
            obj = self.store.get_by_id(oid)
            if strategy == "keep_workspace":
                ws_val = rec.get("workspace_value")
                if ws_val is not None:
                    raw = ws_val.encode("utf-8")
                    parsed = None
                    if obj and obj.get("type_name"):
                        vr = validate_and_normalize(obj["type_name"], raw)
                        raw = vr.canonical_bytes
                        parsed = vr.value
                    mounted = self.mounts.resolve(vpath)
                    if mounted is not None:
                        st = self._get_adapter(mounted[0]).write_atomic(mounted[1], raw)
                    else:
                        st = self.backing.write_atomic(vpath, raw)
                    self.store.update_object_content_meta(
                        oid, raw_bytes=raw, parsed_value=parsed, mtime_ns=st.st_mtime_ns, clear_conflict=True
                    )
                else:
                    self.store.clear_conflict(conflict_id)
            elif strategy == "keep_source":
                raw = self._read_committed_bytes(vpath)
                parsed = None
                if obj and obj.get("type_name"):
                    vr = validate_and_normalize(obj["type_name"], raw)
                    parsed = vr.value
                self.store.update_object_content_meta(oid, raw_bytes=raw, parsed_value=parsed, clear_conflict=True)
            else:
                raise ValueError("strategy must be 'keep_workspace' or 'keep_source'")

            if self.session and obj:
                self.session.notify_inval_inode(self.store.get_ino(oid))
            if self.on_workspace_event:
                self.on_workspace_event(self.name)
            return {"resolved": conflict_id, "strategy": strategy, "virtual_path": vpath}

    # ------------------------------------------------------------------
    # External Backing Change Handler (pyinotify -> FUSE invalidation / Conflicts)
    # ------------------------------------------------------------------

    def _on_external_mount_event(self, mount_id: str, kind: str, real_path: str) -> None:
        with self.lock:
            adapter = self.adapters.get(mount_id)
            if adapter is None:
                return
            spec = adapter.spec
            real_norm = os.path.realpath(real_path)
            if real_norm == adapter.root:
                rel = ""
                vpath = spec.virtual
            elif real_norm.startswith(adapter.root + "/"):
                rel = real_norm[len(adapter.root) + 1 :]
                vpath = normalize_vpath(f"{spec.virtual}/{rel}")
            else:
                return

            parent_vpath = os.path.dirname(vpath) or "/"
            parent_obj = self.store.get_by_path(parent_vpath)
            if self.session and parent_obj:
                self.session.notify_inval_entry(
                    self.store.get_ino(parent_obj["object_id"]), os.path.basename(vpath)
                )

            if kind == "delete":
                obj = self.store.get_by_path(vpath)
                if obj and self.session:
                    self.session.notify_inval_inode(self.store.get_ino(obj["object_id"]))
                return

            if not os.path.isfile(real_norm):
                return

            try:
                st = os.lstat(real_norm)
                ext_digest = adapter.sha256_file(rel)
            except OSError:
                return
            if ext_digest is not None and adapter.is_recent_self_write(real_norm, ext_digest):
                return

            obj = self.store.get_by_path(vpath)
            if obj is None:
                inferred = infer_type_from_filename(os.path.basename(vpath))
                tname = inferred or "file"
                mime = (
                    detect_mime_type(os.path.basename(vpath), adapter.read_prefix(rel, 4096))
                    if tname == "file"
                    else None
                )
                obj = self.store.register_object(
                    vpath,
                    kind="typed" if inferred else "file",
                    type_name=tname,
                    mime_type=mime,
                    mode=st.st_mode,
                    uid=st.st_uid,
                    gid=st.st_gid,
                    source_mount_id=spec.mount_id,
                    source_rel_path=rel,
                    write_authority=spec.write_authority,
                    content_sha256=ext_digest,
                    mtime_ns=st.st_mtime_ns,
                    persist=True,
                )

            oid = obj["object_id"]
            if obj.get("type_name") and not is_streaming_type(obj.get("type_name")):
                try:
                    with open(real_norm, "rb") as fh:
                        ext_bytes = fh.read()
                except OSError:
                    return
                try:
                    vr = validate_and_normalize(obj["type_name"], ext_bytes)
                    # Valid external edit — refresh cleanly unless open dirty handle conflicts
                    has_dirty = any(h.object_id == oid and h.dirty for h in self._handles.values())
                    if has_dirty:
                        self.store.record_conflict(
                            object_id=oid,
                            virtual_path=vpath,
                            reason="External source changed while Workspace edit is in progress",
                            workspace_value=None,
                            external_value=ext_bytes,
                            source_path=real_norm,
                        )
                    else:
                        self.store.update_object_content_meta(
                            oid,
                            raw_bytes=ext_bytes,
                            parsed_value=vr.value,
                            mtime_ns=st.st_mtime_ns,
                            clear_conflict=True,
                            persist=True,
                        )
                except TypedValueError as exc:
                    self.store.record_conflict(
                        object_id=oid,
                        virtual_path=vpath,
                        reason=f"External edit violates authoritative .{obj['type_name']} type: {exc}",
                        workspace_value=None,
                        external_value=ext_bytes,
                        source_path=real_norm,
                    )
            else:
                self.store.update_object_stream_meta(
                    oid,
                    size=st.st_size,
                    mtime_ns=st.st_mtime_ns,
                    mode=st.st_mode,
                    sha256_hex=ext_digest,
                    persist=True,
                )

            if self.session:
                self.session.notify_inval_inode(self.store.get_ino(oid))
            if self.on_workspace_event:
                self.on_workspace_event(self.name)
