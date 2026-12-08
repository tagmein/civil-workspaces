"""Path-confined directory-fd wrapper for accessing a workspace's literal backing files
directly beneath its FUSE3 overmount without recursion or external storage."""

from __future__ import annotations

import errno
import hashlib
import os
import stat
import threading
import uuid
from contextlib import contextmanager
from typing import Iterator


def split_rel_path(vpath: str) -> list[str]:
    """Normalize a workspace virtual path like '/Desktop/four.i32' into safe segments."""
    if not vpath or vpath == "/":
        return []
    cleaned = vpath.lstrip("/")
    if not cleaned:
        return []
    parts = [p for p in cleaned.split("/") if p and p != "."]
    for part in parts:
        if part == ".." or "/" in part or "\x00" in part:
            raise OSError(errno.EINVAL, f"Unsafe path segment: {part!r}")
    return parts


def normalize_vpath(vpath: str) -> str:
    parts = split_rel_path(vpath)
    return "/" + "/".join(parts) if parts else "/"


class BackingDir:
    """Safe `*at(dir_fd, ...)` accessor rooted at an open directory fd of `~/Workspaces/<name>`."""

    def __init__(self, root_path: str, root_fd: int | None = None) -> None:
        self.root_path = os.path.realpath(os.path.abspath(root_path))
        if root_fd is None:
            os.makedirs(self.root_path, exist_ok=True)
            self.root_fd = os.open(
                self.root_path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
            )
        else:
            self.root_fd = root_fd
        self._lock = threading.RLock()
        self._closed = False

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                try:
                    os.close(self.root_fd)
                except OSError:
                    pass

    @contextmanager
    def _open_dir_parts(self, parts: list[str], create: bool = False, mode: int = 0o755) -> Iterator[int]:
        """Walk relative directory parts from root_fd using O_NOFOLLOW."""
        if self._closed:
            raise OSError(errno.EBADF, "BackingDir is closed")
        if not parts:
            yield self.root_fd
            return
        opened: list[int] = []
        cur = self.root_fd
        try:
            for part in parts:
                try:
                    nxt = os.open(
                        part,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                        dir_fd=cur,
                    )
                except FileNotFoundError:
                    if not create:
                        raise
                    os.mkdir(part, mode, dir_fd=cur)
                    nxt = os.open(
                        part,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                        dir_fd=cur,
                    )
                opened.append(nxt)
                cur = nxt
            yield cur
        finally:
            for fd in reversed(opened):
                try:
                    os.close(fd)
                except OSError:
                    pass

    def ensure_dir(self, vpath: str, mode: int = 0o755) -> None:
        parts = split_rel_path(vpath)
        with self._open_dir_parts(parts, create=True, mode=mode):
            pass

    def lstat(self, vpath: str) -> os.stat_result:
        parts = split_rel_path(vpath)
        if not parts:
            return os.fstat(self.root_fd)
        with self._open_dir_parts(parts[:-1]) as pfd:
            return os.lstat(parts[-1], dir_fd=pfd)

    def exists(self, vpath: str) -> bool:
        try:
            self.lstat(vpath)
            return True
        except FileNotFoundError:
            return False
        except NotADirectoryError:
            return False

    def is_dir(self, vpath: str) -> bool:
        try:
            return stat.S_ISDIR(self.lstat(vpath).st_mode)
        except OSError:
            return False

    def listdir(self, vpath: str = "/") -> list[str]:
        parts = split_rel_path(vpath)
        with self._open_dir_parts(parts) as dfd:
            # Open a fresh fd so os.listdir never shares stream offset with root_fd
            scan_fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=dfd)
            try:
                return [
                    name
                    for name in os.listdir(scan_fd)
                    if not name.startswith(".civil-tmp.")
                ]
            finally:
                os.close(scan_fd)

    def read_bytes(self, vpath: str) -> bytes:
        parts = split_rel_path(vpath)
        if not parts:
            raise IsADirectoryError(errno.EISDIR, "Cannot read root directory")
        with self._open_dir_parts(parts[:-1]) as pfd:
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=pfd)
            try:
                chunks: list[bytes] = []
                while True:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                return b"".join(chunks)
            finally:
                os.close(fd)

    def open_file_fd(self, vpath: str, flags: int, mode: int = 0o644) -> int:
        """Open a direct OS fd inside backing_root_fd for streaming pread/pwrite."""
        parts = split_rel_path(vpath)
        if not parts:
            raise IsADirectoryError(errno.EISDIR, "Cannot open root directory as file")
        safe_flags = (flags & ~os.O_DIRECTORY) | os.O_NOFOLLOW | os.O_CLOEXEC
        with self._open_dir_parts(parts[:-1], create=False) as pfd:
            return os.open(parts[-1], safe_flags, stat.S_IMODE(mode), dir_fd=pfd)

    def pread(self, vpath: str, offset: int, size: int) -> bytes:
        parts = split_rel_path(vpath)
        if not parts:
            raise IsADirectoryError(errno.EISDIR, "Cannot read root directory")
        with self._open_dir_parts(parts[:-1]) as pfd:
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=pfd)
            try:
                return os.pread(fd, size, offset)
            finally:
                os.close(fd)

    def read_prefix(self, vpath: str, max_bytes: int = 4096) -> bytes:
        return self.pread(vpath, 0, max_bytes)

    def sha256_file(self, vpath: str, max_bytes: int = 16 * 1024 * 1024) -> str | None:
        """Stream SHA-256 in 64 KiB chunks; returns None for files larger than max_bytes."""
        st = self.lstat(vpath)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return None
        parts = split_rel_path(vpath)
        if not parts:
            return None
        h = hashlib.sha256()
        with self._open_dir_parts(parts[:-1]) as pfd:
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=pfd)
            try:
                while True:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    h.update(chunk)
            finally:
                os.close(fd)
        return h.hexdigest()

    def write_atomic(
        self, vpath: str, data: bytes, mode: int | None = None, create_parents: bool = True
    ) -> os.stat_result:
        parts = split_rel_path(vpath)
        if not parts:
            raise IsADirectoryError(errno.EISDIR, "Cannot write root directory")
        name = parts[-1]
        with self._open_dir_parts(parts[:-1], create=create_parents) as pfd:
            if mode is None:
                try:
                    existing_mode = stat.S_IMODE(os.lstat(name, dir_fd=pfd).st_mode)
                except FileNotFoundError:
                    existing_mode = 0o644
            else:
                existing_mode = stat.S_IMODE(mode)

            tmp_name = f".civil-tmp.{os.getpid()}.{uuid.uuid4().hex[:10]}"
            fd = os.open(
                tmp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC,
                mode=existing_mode,
                dir_fd=pfd,
            )
            try:
                view = memoryview(data)
                written = 0
                while written < len(view):
                    n = os.write(fd, view[written:])
                    if n <= 0:
                        raise OSError(errno.EIO, "Short write to backing file")
                    written += n
                os.fchmod(fd, existing_mode)
                os.fsync(fd)
            except BaseException:
                try:
                    os.close(fd)
                except OSError:
                    pass
                try:
                    os.unlink(tmp_name, dir_fd=pfd)
                except OSError:
                    pass
                raise
            os.close(fd)
            os.rename(tmp_name, name, src_dir_fd=pfd, dst_dir_fd=pfd)
            return os.lstat(name, dir_fd=pfd)

    def create_empty(self, vpath: str, mode: int = 0o644) -> os.stat_result:
        parts = split_rel_path(vpath)
        if not parts:
            raise IsADirectoryError(errno.EISDIR, "Cannot create root directory")
        with self._open_dir_parts(parts[:-1], create=False) as pfd:
            fd = os.open(
                parts[-1],
                os.O_WRONLY | os.O_CREAT | os.O_CLOEXEC,
                mode=stat.S_IMODE(mode),
                dir_fd=pfd,
            )
            try:
                os.fchmod(fd, stat.S_IMODE(mode))
            finally:
                os.close(fd)
            return os.lstat(parts[-1], dir_fd=pfd)

    def mkdir(self, vpath: str, mode: int = 0o755) -> os.stat_result:
        parts = split_rel_path(vpath)
        if not parts:
            raise FileExistsError(errno.EEXIST, "Root exists")
        with self._open_dir_parts(parts[:-1], create=False) as pfd:
            os.mkdir(parts[-1], stat.S_IMODE(mode), dir_fd=pfd)
            return os.lstat(parts[-1], dir_fd=pfd)

    def unlink(self, vpath: str) -> None:
        parts = split_rel_path(vpath)
        if not parts:
            raise OSError(errno.EBUSY, "Cannot unlink root")
        with self._open_dir_parts(parts[:-1], create=False) as pfd:
            os.unlink(parts[-1], dir_fd=pfd)

    def rmdir(self, vpath: str) -> None:
        parts = split_rel_path(vpath)
        if not parts:
            raise OSError(errno.EBUSY, "Cannot rmdir root")
        with self._open_dir_parts(parts[:-1], create=False) as pfd:
            os.rmdir(parts[-1], dir_fd=pfd)

    def rename(self, old_vpath: str, new_vpath: str) -> None:
        old_parts = split_rel_path(old_vpath)
        new_parts = split_rel_path(new_vpath)
        if not old_parts or not new_parts:
            raise OSError(errno.EBUSY, "Cannot rename root")
        with self._open_dir_parts(old_parts[:-1], create=False) as old_pfd:
            with self._open_dir_parts(new_parts[:-1], create=False) as new_pfd:
                os.rename(
                    old_parts[-1],
                    new_parts[-1],
                    src_dir_fd=old_pfd,
                    dst_dir_fd=new_pfd,
                )

    def chmod(self, vpath: str, mode: int) -> os.stat_result:
        parts = split_rel_path(vpath)
        if not parts:
            os.fchmod(self.root_fd, stat.S_IMODE(mode))
            return os.fstat(self.root_fd)
        with self._open_dir_parts(parts[:-1], create=False) as pfd:
            os.chmod(parts[-1], stat.S_IMODE(mode), dir_fd=pfd)
            return os.lstat(parts[-1], dir_fd=pfd)

    def utimens(self, vpath: str, ns: tuple[int, int]) -> os.stat_result:
        parts = split_rel_path(vpath)
        if not parts:
            os.utime(self.root_fd, ns=ns)
            return os.fstat(self.root_fd)
        with self._open_dir_parts(parts[:-1], create=False) as pfd:
            os.utime(parts[-1], ns=ns, dir_fd=pfd, follow_symlinks=False)
            return os.lstat(parts[-1], dir_fd=pfd)

    def symlink(self, vpath: str, target: str) -> os.stat_result:
        parts = split_rel_path(vpath)
        if not parts:
            raise FileExistsError(errno.EEXIST, "Root exists")
        with self._open_dir_parts(parts[:-1], create=False) as pfd:
            os.symlink(target, parts[-1], dir_fd=pfd)
            return os.lstat(parts[-1], dir_fd=pfd)

    def readlink(self, vpath: str) -> str:
        parts = split_rel_path(vpath)
        if not parts:
            raise OSError(errno.EINVAL, "Root is not a symlink")
        with self._open_dir_parts(parts[:-1], create=False) as pfd:
            return os.readlink(parts[-1], dir_fd=pfd)

    def walk(self, start_vpath: str = "/") -> Iterator[tuple[str, list[str], list[str]]]:
        """Recursively walk directories under root_fd without following symlinks."""
        start_norm = normalize_vpath(start_vpath)
        queue: list[str] = [start_norm]
        while queue:
            cur = queue.pop(0)
            try:
                entries = sorted(self.listdir(cur))
            except OSError:
                continue
            dirs: list[str] = []
            files: list[str] = []
            for entry in entries:
                child = f"/{entry}" if cur == "/" else f"{cur}/{entry}"
                try:
                    st = self.lstat(child)
                except OSError:
                    continue
                if stat.S_ISDIR(st.st_mode):
                    dirs.append(entry)
                else:
                    files.append(entry)
            yield cur, dirs, files
            for d in dirs:
                queue.append(f"/{d}" if cur == "/" else f"{cur}/{d}")
