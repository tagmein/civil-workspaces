"""Pure-Python Linux FUSE 7.x low-level wire protocol engine over `/dev/fuse` + `fusermount3`.

Zero external C/pip dependencies: talks directly to the kernel FUSE device opened via
`fusermount3` (`_FUSE_COMMFD` SCM_RIGHTS) and supports multiple concurrent workspace mounts
within a single user daemon process.
"""

from __future__ import annotations

import array
import errno
import logging
import os
import queue
import select
import socket
import stat
import struct
import subprocess
import threading
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

FUSE_KERNEL_VERSION = 7
FUSE_KERNEL_MINOR_VERSION = 31

# Opcodes (verified against Fedora 45 /usr/include/linux/fuse.h)
FUSE_LOOKUP = 1
FUSE_FORGET = 2
FUSE_GETATTR = 3
FUSE_SETATTR = 4
FUSE_READLINK = 5
FUSE_SYMLINK = 6
FUSE_MKNOD = 8
FUSE_MKDIR = 9
FUSE_UNLINK = 10
FUSE_RMDIR = 11
FUSE_RENAME = 12
FUSE_LINK = 13
FUSE_OPEN = 14
FUSE_READ = 15
FUSE_WRITE = 16
FUSE_STATFS = 17
FUSE_RELEASE = 18
FUSE_FSYNC = 20
FUSE_SETXATTR = 21
FUSE_GETXATTR = 22
FUSE_LISTXATTR = 23
FUSE_REMOVEXATTR = 24
FUSE_FLUSH = 25
FUSE_INIT = 26
FUSE_OPENDIR = 27
FUSE_READDIR = 28
FUSE_RELEASEDIR = 29
FUSE_FSYNCDIR = 30
FUSE_ACCESS = 34
FUSE_CREATE = 35
FUSE_INTERRUPT = 36
FUSE_DESTROY = 38
FUSE_BATCH_FORGET = 42
FUSE_RENAME2 = 45
FUSE_LSEEK = 46

# Notify codes
FUSE_NOTIFY_INVAL_INODE = 2
FUSE_NOTIFY_INVAL_ENTRY = 3

# Init flags
FUSE_ASYNC_READ = 1 << 0
FUSE_BIG_WRITES = 1 << 5
FUSE_ATOMIC_O_TRUNC = 1 << 3

# Setattr valid bitmask
FATTR_MODE = 1 << 0
FATTR_UID = 1 << 1
FATTR_GID = 1 << 2
FATTR_SIZE = 1 << 3
FATTR_ATIME = 1 << 4
FATTR_MTIME = 1 << 5
FATTR_FH = 1 << 6
FATTR_ATIME_NOW = 1 << 7
FATTR_MTIME_NOW = 1 << 8
FATTR_CTIME = 1 << 10

# Struct layouts
IN_HEADER_STRUCT = struct.Struct("<IIQQIIIHH")  # 40 bytes
OUT_HEADER_STRUCT = struct.Struct("<IiQ")  # 16 bytes
ATTR_STRUCT = struct.Struct("<QQQQQQIIIIIIIIII")  # 88 bytes
ENTRY_OUT_STRUCT = struct.Struct("<QQQQII")  # 40 bytes (+ 88 attr = 128)
ATTR_OUT_STRUCT = struct.Struct("<QII")  # 16 bytes (+ 88 attr = 104)
INIT_IN_STRUCT = struct.Struct("<IIII")  # first 16 bytes
INIT_OUT_STRUCT = struct.Struct("<IIIIHHIIHHIIH22x")  # 64 bytes
OPEN_IN_STRUCT = struct.Struct("<II")
OPEN_OUT_STRUCT = struct.Struct("<QIi")  # 16 bytes
CREATE_IN_STRUCT = struct.Struct("<IIII")
MKDIR_IN_STRUCT = struct.Struct("<II")
MKNOD_IN_STRUCT = struct.Struct("<IIII")
RENAME_IN_STRUCT = struct.Struct("<Q")
RENAME2_IN_STRUCT = struct.Struct("<QII")
READ_IN_STRUCT = struct.Struct("<QQIIQII")
WRITE_IN_STRUCT = struct.Struct("<QQIIQII")
WRITE_OUT_STRUCT = struct.Struct("<II")
FLUSH_IN_STRUCT = struct.Struct("<QIIQ")
RELEASE_IN_STRUCT = struct.Struct("<QIIQ")
FSYNC_IN_STRUCT = struct.Struct("<QII")
ACCESS_IN_STRUCT = struct.Struct("<II")
SETATTR_IN_STRUCT = struct.Struct("<IIQQQQQQIIIIIIII")
DIRENT_STRUCT = struct.Struct("<QQII")
KSTATFS_STRUCT = struct.Struct("<QQQQQIIII6I")
GETXATTR_IN_STRUCT = struct.Struct("<II")
GETXATTR_OUT_STRUCT = struct.Struct("<II")
NOTIFY_INVAL_INODE_STRUCT = struct.Struct("<Qqq")
NOTIFY_INVAL_ENTRY_STRUCT = struct.Struct("<QII")


@dataclass
class FuseAttr:
    ino: int
    mode: int
    nlink: int = 1
    uid: int = 0
    gid: int = 0
    size: int = 0
    atime_ns: int = 0
    mtime_ns: int = 0
    ctime_ns: int = 0
    rdev: int = 0
    blksize: int = 4096

    def pack(self) -> bytes:
        blocks = (self.size + 511) // 512
        return ATTR_STRUCT.pack(
            self.ino,
            self.size,
            blocks,
            self.atime_ns // 1_000_000_000,
            self.mtime_ns // 1_000_000_000,
            self.ctime_ns // 1_000_000_000,
            self.atime_ns % 1_000_000_000,
            self.mtime_ns % 1_000_000_000,
            self.ctime_ns % 1_000_000_000,
            self.mode,
            self.nlink,
            self.uid,
            self.gid,
            self.rdev,
            self.blksize,
            0,
        )


def fuse_attr_from_stat(ino: int, st: os.stat_result, mode_override: int | None = None) -> FuseAttr:
    return FuseAttr(
        ino=ino,
        mode=st.st_mode if mode_override is None else mode_override,
        nlink=max(1, st.st_nlink),
        uid=st.st_uid,
        gid=st.st_gid,
        size=st.st_size,
        atime_ns=st.st_atime_ns,
        mtime_ns=st.st_mtime_ns,
        ctime_ns=st.st_ctime_ns,
    )


def pack_entry_out(attr: FuseAttr, entry_valid: float = 0.0, attr_valid: float = 0.0) -> bytes:
    ev_s = int(entry_valid)
    ev_ns = int((entry_valid - ev_s) * 1_000_000_000)
    av_s = int(attr_valid)
    av_ns = int((attr_valid - av_s) * 1_000_000_000)
    return ENTRY_OUT_STRUCT.pack(attr.ino, 1, ev_s, av_s, ev_ns, av_ns) + attr.pack()


def pack_attr_out(attr: FuseAttr, attr_valid: float = 0.0) -> bytes:
    av_s = int(attr_valid)
    av_ns = int((attr_valid - av_s) * 1_000_000_000)
    return ATTR_OUT_STRUCT.pack(av_s, av_ns, 0) + attr.pack()


def pack_dirent(ino: int, off: int, name: str, mode: int) -> bytes:
    name_b = name.encode("utf-8")
    dtype = (mode >> 12) & 0xF
    raw = DIRENT_STRUCT.pack(ino, off, len(name_b), dtype) + name_b
    pad = (-len(raw)) & 7
    if pad:
        raw += b"\x00" * pad
    return raw


def mount_fuse3(mountpoint: str, fsname: str, subtype: str = "civilfs") -> int:
    """Invoke `fusermount3` and receive the kernel `/dev/fuse` fd via SCM_RIGHTS."""
    parent_sock, child_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        child_fd = child_sock.fileno()
        os.set_inheritable(child_fd, True)
        opts = f"rw,nosuid,nodev,default_permissions,fsname={fsname},subtype={subtype}"
        env = dict(os.environ)
        env["_FUSE_COMMFD"] = str(child_fd)
        proc = subprocess.Popen(
            ["fusermount3", "-o", opts, "--", mountpoint],
            env=env,
            pass_fds=(child_fd,),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        child_sock.close()
        child_sock = None  # type: ignore[assignment]

        fds = array.array("i")
        msg, ancdata, _flags, _addr = parent_sock.recvmsg(
            16, socket.CMSG_LEN(fds.itemsize)
        )
        for cmsg_level, cmsg_type, cmsg_data in ancdata:
            if cmsg_level == socket.SOL_SOCKET and cmsg_type == socket.SCM_RIGHTS:
                fds.frombytes(
                    cmsg_data[: len(cmsg_data) - (len(cmsg_data) % fds.itemsize)]
                )
        _, stderr = proc.communicate(timeout=10)
        if proc.returncode != 0 or not fds:
            for fd in fds:
                try:
                    os.close(fd)
                except OSError:
                    pass
            err_msg = stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(
                f"fusermount3 failed for {mountpoint!r} (rc={proc.returncode}): {err_msg}"
            )
        fuse_fd = fds[0]
        os.set_inheritable(fuse_fd, False)
        return fuse_fd
    finally:
        try:
            parent_sock.close()
        except OSError:
            pass
        if child_sock is not None:
            try:
                child_sock.close()
            except OSError:
                pass


def unmount_fuse3(mountpoint: str, lazy_fallback: bool = True) -> bool:
    """Cleanly unmount a FUSE3 mountpoint via `fusermount3 -u`."""
    res = subprocess.run(
        ["fusermount3", "-u", mountpoint],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if res.returncode == 0:
        return True
    if lazy_fallback:
        res2 = subprocess.run(
            ["fusermount3", "-uz", mountpoint],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        return res2.returncode == 0
    return False


class FuseSession:
    """Runs a dedicated FUSE3 dispatch loop for one mounted workspace."""

    def __init__(self, mountpoint: str, fsname: str, handler: Any) -> None:
        self.mountpoint = os.path.abspath(mountpoint)
        self.fsname = fsname
        self.handler = handler
        self.fuse_fd: int | None = None
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._notify_queue: queue.Queue[bytes | None] = queue.Queue()
        self._notify_thread: threading.Thread | None = None
        self._write_lock = threading.Lock()
        self.max_write = 131072
        self._mounted = False

    @property
    def is_mounted(self) -> bool:
        return self._mounted and self.fuse_fd is not None

    def start(self) -> None:
        self.fuse_fd = mount_fuse3(self.mountpoint, self.fsname)
        self._mounted = True
        self._stop_event.clear()
        self._notify_thread = threading.Thread(
            target=self._notify_loop, name=f"fuse-notify-{self.fsname}", daemon=True
        )
        self._notify_thread.start()
        self._thread = threading.Thread(
            target=self._serve_loop, name=f"fuse-{self.fsname}", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._notify_queue.put(None)
        if self._mounted:
            unmount_fuse3(self.mountpoint, lazy_fallback=True)
            self._mounted = False
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        if self._notify_thread is not None and self._notify_thread.is_alive():
            self._notify_thread.join(timeout=1.0)
        if self.fuse_fd is not None:
            try:
                os.close(self.fuse_fd)
            except OSError:
                pass
            self.fuse_fd = None

    def _notify_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                pkt = self._notify_queue.get(timeout=0.25)
            except queue.Empty:
                continue
            if pkt is None:
                break
            if not self.is_mounted or self.fuse_fd is None:
                continue
            try:
                with self._write_lock:
                    if self.fuse_fd is not None:
                        os.write(self.fuse_fd, pkt)
            except OSError:
                pass

    def notify_inval_inode(self, ino: int, off: int = 0, length: int = 0) -> None:
        if not self.is_mounted or self.fuse_fd is None:
            return
        payload = NOTIFY_INVAL_INODE_STRUCT.pack(ino, off, length)
        hdr = OUT_HEADER_STRUCT.pack(
            OUT_HEADER_STRUCT.size + len(payload), FUSE_NOTIFY_INVAL_INODE, 0
        )
        self._notify_queue.put(hdr + payload)

    def notify_inval_entry(self, parent_ino: int, name: str) -> None:
        if not self.is_mounted or self.fuse_fd is None:
            return
        name_b = name.encode("utf-8")
        payload = NOTIFY_INVAL_ENTRY_STRUCT.pack(parent_ino, len(name_b), 0) + name_b + b"\x00"
        hdr = OUT_HEADER_STRUCT.pack(
            OUT_HEADER_STRUCT.size + len(payload), FUSE_NOTIFY_INVAL_ENTRY, 0
        )
        self._notify_queue.put(hdr + payload)

    def _reply(self, unique: int, error: int = 0, payload: bytes = b"") -> None:
        if self.fuse_fd is None:
            return
        hdr = OUT_HEADER_STRUCT.pack(
            OUT_HEADER_STRUCT.size + len(payload), -abs(error) if error else 0, unique
        )
        try:
            with self._write_lock:
                if self.fuse_fd is not None:
                    os.write(self.fuse_fd, hdr + payload)
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENODEV, errno.EBADF):
                log.debug("FUSE reply write error: %s", exc)

    def _serve_loop(self) -> None:
        buf_size = self.max_write + 8192
        while not self._stop_event.is_set() and self.fuse_fd is not None:
            try:
                rlist, _, _ = select.select([self.fuse_fd], [], [], 0.25)
                if not rlist:
                    continue
                data = os.read(self.fuse_fd, buf_size)
            except OSError as exc:
                if exc.errno in (errno.EINTR, errno.EAGAIN):
                    continue
                if exc.errno in (errno.ENODEV, errno.EBADF):
                    break
                log.warning("FUSE read error on %s: %s", self.mountpoint, exc)
                break
            if not data or len(data) < IN_HEADER_STRUCT.size:
                continue
            self._handle_packet(data)
        self._mounted = False

    def _handle_packet(self, data: bytes) -> None:
        length, opcode, unique, nodeid, uid, gid, pid, _ext, _pad = IN_HEADER_STRUCT.unpack_from(
            data, 0
        )
        body = data[IN_HEADER_STRUCT.size : length]

        if opcode in (FUSE_FORGET, FUSE_BATCH_FORGET):
            # Kernel expects NO reply to FORGET
            return

        if opcode == FUSE_DESTROY:
            self._reply(unique, 0)
            self._stop_event.set()
            return

        if opcode == FUSE_INTERRUPT:
            return

        if opcode == FUSE_INIT:
            major, minor, max_ra, in_flags = INIT_IN_STRUCT.unpack_from(body, 0)
            out_minor = min(minor, FUSE_KERNEL_MINOR_VERSION)
            out_flags = in_flags & (FUSE_ASYNC_READ | FUSE_BIG_WRITES | FUSE_ATOMIC_O_TRUNC)
            payload = INIT_OUT_STRUCT.pack(
                FUSE_KERNEL_VERSION,
                out_minor,
                max_ra,
                out_flags,
                12,  # max_background
                9,  # congestion_threshold
                self.max_write,
                1,  # time_gran
                32,  # max_pages
                0,  # map_alignment
                0,  # flags2
                0,  # max_stack_depth
                0,  # request_timeout
            )
            self._reply(unique, 0, payload)
            return

        try:
            self._dispatch(opcode, unique, nodeid, uid, gid, pid, body)
        except OSError as exc:
            err = exc.errno if exc.errno else errno.EIO
            self._reply(unique, err)
        except Exception:
            log.exception("Unhandled FUSE opcode=%s nodeid=%s", opcode, nodeid)
            self._reply(unique, errno.EIO)

    def _dispatch(
        self,
        opcode: int,
        unique: int,
        nodeid: int,
        uid: int,
        gid: int,
        pid: int,
        body: bytes,
    ) -> None:
        h = self.handler

        if opcode == FUSE_LOOKUP:
            name = body.split(b"\x00", 1)[0].decode("utf-8", errors="surrogateescape")
            attr = h.lookup(nodeid, name)
            self._reply(unique, 0, pack_entry_out(attr))
            return

        if opcode == FUSE_GETATTR:
            attr = h.getattr(nodeid)
            self._reply(unique, 0, pack_attr_out(attr))
            return

        if opcode == FUSE_SETATTR:
            (
                valid,
                _pad,
                fh,
                size,
                _lock_owner,
                atime,
                mtime,
                _ctime,
                atimensec,
                mtimensec,
                _ctimensec,
                mode,
                _u4,
                new_uid,
                new_gid,
                _u5,
            ) = SETATTR_IN_STRUCT.unpack_from(body, 0)
            attr = h.setattr(
                nodeid,
                valid=valid,
                fh=fh if (valid & FATTR_FH) else None,
                size=size if (valid & FATTR_SIZE) else None,
                mode=mode if (valid & FATTR_MODE) else None,
                uid=new_uid if (valid & FATTR_UID) else None,
                gid=new_gid if (valid & FATTR_GID) else None,
                atime_ns=(atime * 1_000_000_000 + atimensec) if (valid & FATTR_ATIME) else None,
                mtime_ns=(mtime * 1_000_000_000 + mtimensec) if (valid & FATTR_MTIME) else None,
                atime_now=bool(valid & FATTR_ATIME_NOW),
                mtime_now=bool(valid & FATTR_MTIME_NOW),
            )
            self._reply(unique, 0, pack_attr_out(attr))
            return

        if opcode == FUSE_OPENDIR:
            fh = h.opendir(nodeid)
            self._reply(unique, 0, OPEN_OUT_STRUCT.pack(fh, 0, 0))
            return

        if opcode == FUSE_READDIR:
            fh, offset, size, _rf, _lo, _fl, _p = READ_IN_STRUCT.unpack_from(body, 0)
            entries = h.readdir(nodeid, fh)
            out = bytearray()
            for idx in range(offset, len(entries)):
                ino, name, mode = entries[idx]
                ent = pack_dirent(ino, idx + 1, name, mode)
                if len(out) + len(ent) > size:
                    break
                out.extend(ent)
            self._reply(unique, 0, bytes(out))
            return

        if opcode == FUSE_RELEASEDIR:
            fh, _fl, _rf, _lo = RELEASE_IN_STRUCT.unpack_from(body, 0)
            h.releasedir(fh)
            self._reply(unique, 0)
            return

        if opcode == FUSE_OPEN:
            flags, _of = OPEN_IN_STRUCT.unpack_from(body, 0)
            fh = h.open(nodeid, flags)
            self._reply(unique, 0, OPEN_OUT_STRUCT.pack(fh, 0, 0))
            return

        if opcode == FUSE_CREATE:
            flags, mode, umask, _of = CREATE_IN_STRUCT.unpack_from(body, 0)
            name = (
                body[CREATE_IN_STRUCT.size :]
                .split(b"\x00", 1)[0]
                .decode("utf-8", errors="surrogateescape")
            )
            attr, fh = h.create(nodeid, name, mode & ~umask, flags)
            payload = pack_entry_out(attr) + OPEN_OUT_STRUCT.pack(fh, 0, 0)
            self._reply(unique, 0, payload)
            return

        if opcode == FUSE_READ:
            fh, offset, size, _rf, _lo, _fl, _p = READ_IN_STRUCT.unpack_from(body, 0)
            chunk = h.read(nodeid, fh, offset, size)
            self._reply(unique, 0, chunk)
            return

        if opcode == FUSE_WRITE:
            fh, offset, size, _wf, _lo, _fl, _p = WRITE_IN_STRUCT.unpack_from(body, 0)
            wdata = body[WRITE_IN_STRUCT.size : WRITE_IN_STRUCT.size + size]
            written = h.write(nodeid, fh, offset, wdata)
            self._reply(unique, 0, WRITE_OUT_STRUCT.pack(written, 0))
            return

        if opcode == FUSE_FLUSH:
            fh, _u, _p, _lo = FLUSH_IN_STRUCT.unpack_from(body, 0)
            h.flush(nodeid, fh)
            self._reply(unique, 0)
            return

        if opcode == FUSE_FSYNC:
            fh, _ff, _p = FSYNC_IN_STRUCT.unpack_from(body, 0)
            h.flush(nodeid, fh)
            self._reply(unique, 0)
            return

        if opcode == FUSE_RELEASE:
            fh, _fl, _rf, _lo = RELEASE_IN_STRUCT.unpack_from(body, 0)
            h.release(nodeid, fh)
            self._reply(unique, 0)
            return

        if opcode == FUSE_MKDIR:
            mode, umask = MKDIR_IN_STRUCT.unpack_from(body, 0)
            name = (
                body[MKDIR_IN_STRUCT.size :]
                .split(b"\x00", 1)[0]
                .decode("utf-8", errors="surrogateescape")
            )
            attr = h.mkdir(nodeid, name, mode & ~umask)
            self._reply(unique, 0, pack_entry_out(attr))
            return

        if opcode == FUSE_MKNOD:
            mode, _rdev, umask, _pad = MKNOD_IN_STRUCT.unpack_from(body, 0)
            name = (
                body[MKNOD_IN_STRUCT.size :]
                .split(b"\x00", 1)[0]
                .decode("utf-8", errors="surrogateescape")
            )
            if not stat.S_ISREG(mode):
                self._reply(unique, errno.EPERM)
                return
            attr, fh = h.create(nodeid, name, mode & ~umask, os.O_WRONLY | os.O_CREAT)
            h.release(attr.ino, fh)
            self._reply(unique, 0, pack_entry_out(attr))
            return

        if opcode == FUSE_UNLINK:
            name = body.split(b"\x00", 1)[0].decode("utf-8", errors="surrogateescape")
            h.unlink(nodeid, name)
            self._reply(unique, 0)
            return

        if opcode == FUSE_RMDIR:
            name = body.split(b"\x00", 1)[0].decode("utf-8", errors="surrogateescape")
            h.rmdir(nodeid, name)
            self._reply(unique, 0)
            return

        if opcode in (FUSE_RENAME, FUSE_RENAME2):
            if opcode == FUSE_RENAME2:
                newdir, rflags, _pad = RENAME2_IN_STRUCT.unpack_from(body, 0)
                rest = body[RENAME2_IN_STRUCT.size :]
            else:
                (newdir,) = RENAME_IN_STRUCT.unpack_from(body, 0)
                rflags = 0
                rest = body[RENAME_IN_STRUCT.size :]
            parts = rest.split(b"\x00")
            old_name = parts[0].decode("utf-8", errors="surrogateescape")
            new_name = parts[1].decode("utf-8", errors="surrogateescape") if len(parts) > 1 else ""
            h.rename(nodeid, old_name, newdir, new_name, rflags)
            self._reply(unique, 0)
            return

        if opcode == FUSE_SYMLINK:
            parts = body.split(b"\x00")
            name = parts[0].decode("utf-8", errors="surrogateescape")
            target = parts[1].decode("utf-8", errors="surrogateescape") if len(parts) > 1 else ""
            attr = h.symlink(nodeid, name, target)
            self._reply(unique, 0, pack_entry_out(attr))
            return

        if opcode == FUSE_READLINK:
            target = h.readlink(nodeid)
            self._reply(unique, 0, target.encode("utf-8"))
            return

        if opcode == FUSE_ACCESS:
            mask, _pad = ACCESS_IN_STRUCT.unpack_from(body, 0)
            h.access(nodeid, mask)
            self._reply(unique, 0)
            return

        if opcode == FUSE_STATFS:
            st = h.statfs()
            payload = KSTATFS_STRUCT.pack(
                st.f_blocks,
                st.f_bfree,
                st.f_bavail,
                st.f_files,
                st.f_ffree,
                st.f_bsize,
                st.f_namemax,
                st.f_frsize,
                0,
                0,
                0,
                0,
                0,
                0,
                0,
            )
            self._reply(unique, 0, payload)
            return

        if opcode == FUSE_GETXATTR:
            out_size, _pad = GETXATTR_IN_STRUCT.unpack_from(body, 0)
            xname = (
                body[GETXATTR_IN_STRUCT.size :]
                .split(b"\x00", 1)[0]
                .decode("utf-8", errors="surrogateescape")
            )
            val = h.getxattr(nodeid, xname)
            if out_size == 0:
                self._reply(unique, 0, GETXATTR_OUT_STRUCT.pack(len(val), 0))
            elif out_size < len(val):
                self._reply(unique, errno.ERANGE)
            else:
                self._reply(unique, 0, val)
            return

        if opcode == FUSE_LISTXATTR:
            out_size, _pad = GETXATTR_IN_STRUCT.unpack_from(body, 0)
            names = h.listxattr(nodeid)
            raw = b"".join(n.encode("utf-8") + b"\x00" for n in names)
            if out_size == 0:
                self._reply(unique, 0, GETXATTR_OUT_STRUCT.pack(len(raw), 0))
            elif out_size < len(raw):
                self._reply(unique, errno.ERANGE)
            else:
                self._reply(unique, 0, raw)
            return

        if opcode in (FUSE_SETXATTR, FUSE_REMOVEXATTR, FUSE_LSEEK, FUSE_LINK):
            self._reply(unique, errno.EOPNOTSUPP)
            return

        self._reply(unique, errno.ENOSYS)
