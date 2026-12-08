"""External source adapters (real-filesystem bridge) and pyinotify external change watcher."""

from __future__ import annotations

import errno
import hashlib
import os
import stat
import threading
import time
import uuid
from typing import Callable

import pyinotify

from .mounts import MountSpec
from .store import sha256_bytes


class FilesystemAdapter:
    """Bridges a MountSpec (`adapter == 'filesystem'`) to a real host directory."""

    def __init__(self, spec: MountSpec) -> None:
        self.spec = spec
        self.root = os.path.realpath(spec.source_expanded)
        self._lock = threading.RLock()
        self._recent_self_writes: dict[str, tuple[str, float]] = {}

    def resolve_real_path(self, rel_path: str) -> str:
        rel = rel_path.lstrip("/")
        if not rel:
            return self.root
        parts = [p for p in rel.split("/") if p and p != "."]
        for p in parts:
            if p == ".." or "\x00" in p:
                raise OSError(errno.EINVAL, f"Unsafe relative path: {rel_path!r}")
        joined = os.path.join(self.root, *parts)
        parent_real = os.path.realpath(os.path.dirname(joined))
        if parent_real != self.root and not parent_real.startswith(self.root + "/"):
            raise OSError(errno.EACCES, "Path escapes mount source directory")
        return os.path.join(parent_real, os.path.basename(joined))

    def mark_self_write(self, real_path: str, digest: str) -> None:
        with self._lock:
            now = time.monotonic()
            self._recent_self_writes[os.path.realpath(real_path)] = (digest, now)
            # Prune old entries
            expired = [k for k, (_, ts) in self._recent_self_writes.items() if now - ts > 10.0]
            for k in expired:
                del self._recent_self_writes[k]

    def is_recent_self_write(self, real_path: str, digest: str) -> bool:
        with self._lock:
            entry = self._recent_self_writes.get(os.path.realpath(real_path))
            if not entry:
                return False
            saved_digest, ts = entry
            return saved_digest == digest and (time.monotonic() - ts) < 5.0

    def ensure_root_exists(self) -> None:
        if self.spec.permissions == "rw":
            os.makedirs(self.root, exist_ok=True)

    def lstat(self, rel_path: str) -> os.stat_result:
        rpath = self.resolve_real_path(rel_path)
        return os.lstat(rpath)

    def exists(self, rel_path: str) -> bool:
        try:
            self.lstat(rel_path)
            return True
        except OSError:
            return False

    def listdir(self, rel_path: str) -> list[str]:
        rpath = self.resolve_real_path(rel_path)
        if not os.path.exists(rpath):
            return []
        return [
            name
            for name in sorted(os.listdir(rpath))
            if not name.startswith(".civil-tmp.")
        ]

    def read_bytes(self, rel_path: str) -> bytes:
        rpath = self.resolve_real_path(rel_path)
        with open(rpath, "rb") as fh:
            return fh.read()

    def open_file_fd(self, rel_path: str, flags: int, mode: int = 0o644) -> int:
        accmode = flags & os.O_ACCMODE
        if (accmode in (os.O_WRONLY, os.O_RDWR) or (flags & (os.O_CREAT | os.O_TRUNC))) and self.spec.permissions != "rw":
            raise OSError(errno.EROFS, "Mount is read-only")
        rpath = self.resolve_real_path(rel_path)
        safe_flags = (flags & ~os.O_DIRECTORY) | os.O_NOFOLLOW | os.O_CLOEXEC
        return os.open(rpath, safe_flags, stat.S_IMODE(mode))

    def pread(self, rel_path: str, offset: int, size: int) -> bytes:
        rpath = self.resolve_real_path(rel_path)
        fd = os.open(rpath, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            return os.pread(fd, size, offset)
        finally:
            os.close(fd)

    def read_prefix(self, rel_path: str, max_bytes: int = 4096) -> bytes:
        return self.pread(rel_path, 0, max_bytes)

    def sha256_file(self, rel_path: str, max_bytes: int = 16 * 1024 * 1024) -> str | None:
        rpath = self.resolve_real_path(rel_path)
        st = os.lstat(rpath)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return None
        h = hashlib.sha256()
        with open(rpath, "rb") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()

    def write_atomic(self, rel_path: str, data: bytes, mode: int | None = None) -> os.stat_result:
        if self.spec.permissions != "rw":
            raise OSError(errno.EROFS, "Mount is read-only")
        self.ensure_root_exists()
        rpath = self.resolve_real_path(rel_path)
        parent = os.path.dirname(rpath)
        os.makedirs(parent, exist_ok=True)
        if mode is None:
            try:
                existing_mode = stat.S_IMODE(os.lstat(rpath).st_mode)
            except FileNotFoundError:
                existing_mode = 0o644
        else:
            existing_mode = stat.S_IMODE(mode)

        tmp_path = os.path.join(parent, f".civil-tmp.{os.getpid()}.{uuid.uuid4().hex[:10]}")
        digest = sha256_bytes(data)
        self.mark_self_write(rpath, digest)
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, existing_mode)
        try:
            view = memoryview(data)
            written = 0
            while written < len(view):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError(errno.EIO, "Short write")
                written += n
            os.fchmod(fd, existing_mode)
            os.fsync(fd)
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        os.close(fd)
        os.rename(tmp_path, rpath)
        self.mark_self_write(rpath, digest)
        return os.lstat(rpath)

    def create_empty(self, rel_path: str, mode: int = 0o644) -> os.stat_result:
        if self.spec.permissions != "rw":
            raise OSError(errno.EROFS, "Mount is read-only")
        self.ensure_root_exists()
        rpath = self.resolve_real_path(rel_path)
        os.makedirs(os.path.dirname(rpath), exist_ok=True)
        self.mark_self_write(rpath, sha256_bytes(b""))
        fd = os.open(rpath, os.O_WRONLY | os.O_CREAT | os.O_CLOEXEC, stat.S_IMODE(mode))
        try:
            os.fchmod(fd, stat.S_IMODE(mode))
        finally:
            os.close(fd)
        return os.lstat(rpath)

    def mkdir(self, rel_path: str, mode: int = 0o755) -> os.stat_result:
        if self.spec.permissions != "rw":
            raise OSError(errno.EROFS, "Mount is read-only")
        self.ensure_root_exists()
        rpath = self.resolve_real_path(rel_path)
        os.mkdir(rpath, stat.S_IMODE(mode))
        return os.lstat(rpath)

    def unlink(self, rel_path: str) -> None:
        if self.spec.permissions != "rw":
            raise OSError(errno.EROFS, "Mount is read-only")
        if self.spec.on_delete == "forbid":
            raise OSError(errno.EACCES, "Mount policy forbids deletion")
        if self.spec.on_delete == "untrack":
            return
        rpath = self.resolve_real_path(rel_path)
        os.unlink(rpath)

    def rmdir(self, rel_path: str) -> None:
        if self.spec.permissions != "rw":
            raise OSError(errno.EROFS, "Mount is read-only")
        if self.spec.on_delete == "forbid":
            raise OSError(errno.EACCES, "Mount policy forbids deletion")
        if self.spec.on_delete == "untrack":
            return
        rpath = self.resolve_real_path(rel_path)
        os.rmdir(rpath)

    def rename(self, old_rel: str, new_rel: str) -> None:
        if self.spec.permissions != "rw":
            raise OSError(errno.EROFS, "Mount is read-only")
        if self.spec.on_rename == "forbid":
            raise OSError(errno.EACCES, "Mount policy forbids rename")
        old_r = self.resolve_real_path(old_rel)
        new_r = self.resolve_real_path(new_rel)
        os.rename(old_r, new_r)

    def chmod(self, rel_path: str, mode: int) -> os.stat_result:
        if self.spec.permissions != "rw":
            raise OSError(errno.EROFS, "Mount is read-only")
        rpath = self.resolve_real_path(rel_path)
        os.chmod(rpath, stat.S_IMODE(mode))
        return os.lstat(rpath)

    def utimens(self, rel_path: str, ns: tuple[int, int]) -> os.stat_result:
        if self.spec.permissions != "rw":
            raise OSError(errno.EROFS, "Mount is read-only")
        rpath = self.resolve_real_path(rel_path)
        os.utime(rpath, ns=ns, follow_symlinks=False)
        return os.lstat(rpath)

    def symlink(self, rel_path: str, target: str) -> os.stat_result:
        if self.spec.permissions != "rw":
            raise OSError(errno.EROFS, "Mount is read-only")
        rpath = self.resolve_real_path(rel_path)
        os.symlink(target, rpath)
        return os.lstat(rpath)

    def readlink(self, rel_path: str) -> str:
        rpath = self.resolve_real_path(rel_path)
        return os.readlink(rpath)


class _MountEventHandler(pyinotify.ProcessEvent):
    def my_init(self, callback: Callable[[str, str], None]) -> None:
        self._callback = callback

    def _emit(self, kind: str, event: pyinotify.Event) -> None:
        if event.name and event.name.startswith(".civil-tmp."):
            return
        self._callback(kind, event.pathname)

    def process_IN_CLOSE_WRITE(self, event: pyinotify.Event) -> None:
        self._emit("modify", event)

    def process_IN_MOVED_TO(self, event: pyinotify.Event) -> None:
        self._emit("modify", event)

    def process_IN_CREATE(self, event: pyinotify.Event) -> None:
        self._emit("create", event)

    def process_IN_DELETE(self, event: pyinotify.Event) -> None:
        self._emit("delete", event)

    def process_IN_MOVED_FROM(self, event: pyinotify.Event) -> None:
        self._emit("delete", event)

    def process_IN_ATTRIB(self, event: pyinotify.Event) -> None:
        self._emit("attrib", event)


class ExternalMountWatcher:
    """Watches real host directories bound via System/Mounts/ and reports external edits."""

    MASK = (
        pyinotify.IN_CLOSE_WRITE
        | pyinotify.IN_MOVED_TO
        | pyinotify.IN_MOVED_FROM
        | pyinotify.IN_CREATE
        | pyinotify.IN_DELETE
        | pyinotify.IN_ATTRIB
    )

    def __init__(self, on_external_event: Callable[[str, str, str], None]) -> None:
        self._on_external_event = on_external_event  # (mount_id, kind, real_path)
        self._wm = pyinotify.WatchManager()
        self._lock = threading.RLock()
        self._watched_roots: dict[str, tuple[str, list[int]]] = {}  # mount_id -> (root, wds)
        self._handler = _MountEventHandler(callback=self._dispatch)
        self._notifier = pyinotify.ThreadedNotifier(self._wm, self._handler)
        self._notifier.daemon = True
        self._started = False

    def start(self) -> None:
        with self._lock:
            if not self._started:
                self._started = True
                self._notifier.start()

    def stop(self) -> None:
        with self._lock:
            if self._started:
                self._started = False
                try:
                    self._notifier.stop()
                except Exception:
                    pass

    def sync_mounts(self, specs: dict[str, MountSpec]) -> None:
        with self._lock:
            desired: dict[str, str] = {
                spec.mount_id: os.path.realpath(spec.source_expanded)
                for spec in specs.values()
                if spec.adapter == "filesystem" and os.path.isdir(spec.source_expanded)
            }
            # Remove stale watches
            for mid in list(self._watched_roots.keys()):
                if mid not in desired or self._watched_roots[mid][0] != desired[mid]:
                    _, wds = self._watched_roots.pop(mid)
                    try:
                        self._wm.rm_watch(wds, rec=True, quiet=True)
                    except Exception:
                        pass
            # Add new watches
            for mid, root in desired.items():
                if mid not in self._watched_roots:
                    res = self._wm.add_watch(root, self.MASK, rec=True, auto_add=True, quiet=True)
                    wds = [wd for wd in res.values() if wd > 0]
                    self._watched_roots[mid] = (root, wds)

    def _dispatch(self, kind: str, real_path: str) -> None:
        norm = os.path.realpath(real_path)
        with self._lock:
            matches = [
                mid
                for mid, (root, _) in self._watched_roots.items()
                if norm == root or norm.startswith(root + "/")
            ]
        for mid in matches:
            try:
                self._on_external_event(mid, kind, real_path)
            except Exception:
                pass
