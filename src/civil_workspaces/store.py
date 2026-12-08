"""Pure Civil-format in-workspace metadata store (zero SQL, zero external databases).

All workspace metadata lives strictly inside `~/Workspaces/<name>/System/` as literal
Civil-format files validated through `civil_workspaces.types`:
  - System/workspace.record
  - System/objects.dict
  - System/paths.dict
  - System/inodes.dict
  - System/next_ino.u64
  - System/relationships.list
  - System/history.list
  - System/Mounts/*.record (or *.dict / *.mount)
  - System/Conflicts/<conflict_id>.record
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import stat
import threading
import time
import uuid
from typing import Any

from .backing import BackingDir, normalize_vpath
from .types import (
    TypedValueError,
    detect_mime_type,
    extract_ref_targets,
    infer_type_from_filename,
    is_streaming_type,
    sidecar_path_for,
    sidecar_target_for,
    validate_and_normalize,
)

FUSE_ROOT_ID = 1

SYSTEM_DIR = "/System"
MOUNTS_DIR = "/System/Mounts"
CONFLICTS_DIR = "/System/Conflicts"

WORKSPACE_RECORD_PATH = "/System/workspace.record"
OBJECTS_DICT_PATH = "/System/objects.dict"
PATHS_DICT_PATH = "/System/paths.dict"
INODES_DICT_PATH = "/System/inodes.dict"
NEXT_INO_PATH = "/System/next_ino.u64"
RELATIONSHIPS_LIST_PATH = "/System/relationships.list"
HISTORY_LIST_PATH = "/System/history.list"

READONLY_SYSTEM_FILES: frozenset[str] = frozenset(
    {
        OBJECTS_DICT_PATH,
        PATHS_DICT_PATH,
        INODES_DICT_PATH,
        NEXT_INO_PATH,
        RELATIONSHIPS_LIST_PATH,
        HISTORY_LIST_PATH,
    }
)

RESERVED_SYSTEM_DIRS: frozenset[str] = frozenset(
    {SYSTEM_DIR, MOUNTS_DIR, CONFLICTS_DIR}
)

MAX_HISTORY_EVENTS = 500


def _now_iso() -> str:
    return (
        dt.datetime.now(dt.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class WorkspaceStore:
    """In-memory indexed ontology backed purely by Civil files inside `<workspace>/System/`."""

    def __init__(self, name: str, backing: BackingDir) -> None:
        self.name = name
        self.backing = backing
        self.lock = threading.RLock()

        self.workspace_meta: dict[str, Any] = {}
        self.objects: dict[str, dict[str, Any]] = {}  # object_id -> object dict
        self.paths: dict[str, str] = {}  # virtual_path -> object_id
        self.inodes: dict[str, int] = {}  # object_id -> ino
        self.ino_to_object: dict[int, str] = {}  # ino -> object_id
        self.next_ino: int = 2
        self.relationships: list[dict[str, Any]] = []
        self.history: list[dict[str, Any]] = []
        self.conflicts: dict[str, dict[str, Any]] = {}  # conflict_id -> conflict record

        self._bootstrap_and_load()

    # ------------------------------------------------------------------
    # Bootstrap & Atomic Civil-Format Persistence
    # ------------------------------------------------------------------

    def _write_civil_file(self, vpath: str, type_name: str, value: Any, mode: int = 0o644) -> None:
        if type_name == "u64":
            raw = f"{int(value)}\n".encode("utf-8")
        else:
            raw = (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8")
        validated = validate_and_normalize(type_name, raw)
        self.backing.write_atomic(vpath, validated.canonical_bytes, mode=mode, create_parents=True)

    def _read_civil_file(self, vpath: str, type_name: str, default: Any) -> Any:
        if not self.backing.exists(vpath):
            return default
        raw = self.backing.read_bytes(vpath)
        res = validate_and_normalize(type_name, raw)
        return res.value

    def _bootstrap_and_load(self) -> None:
        with self.lock:
            self.backing.ensure_dir(SYSTEM_DIR, 0o755)
            self.backing.ensure_dir(MOUNTS_DIR, 0o755)
            self.backing.ensure_dir(CONFLICTS_DIR, 0o755)

            if self.backing.exists(WORKSPACE_RECORD_PATH):
                self.workspace_meta = self._read_civil_file(WORKSPACE_RECORD_PATH, "record", {})
                self.workspace_meta.setdefault("workspace_id", str(uuid.uuid4()))
                self.workspace_meta["name"] = self.name
                self.workspace_meta.setdefault("auto_mount", True)
                self.workspace_meta.setdefault("show_system", False)
                self.workspace_meta.setdefault("created_at", _now_iso())
            else:
                self.workspace_meta = {
                    "workspace_id": str(uuid.uuid4()),
                    "name": self.name,
                    "auto_mount": True,
                    "show_system": False,
                    "created_at": _now_iso(),
                }
            self._write_civil_file(WORKSPACE_RECORD_PATH, "record", self.workspace_meta)

            self.objects = self._read_civil_file(OBJECTS_DICT_PATH, "dict", {})
            self.paths = self._read_civil_file(PATHS_DICT_PATH, "dict", {})
            raw_inodes = self._read_civil_file(INODES_DICT_PATH, "dict", {})
            self.inodes = {str(k): int(v) for k, v in raw_inodes.items()}
            self.ino_to_object = {ino: oid for oid, ino in self.inodes.items()}
            self.next_ino = int(
                self._read_civil_file(
                    NEXT_INO_PATH,
                    "u64",
                    max(self.inodes.values(), default=1) + 1,
                )
            )
            if self.next_ino <= max(self.inodes.values(), default=1):
                self.next_ino = max(self.inodes.values(), default=1) + 1
            self.relationships = self._read_civil_file(RELATIONSHIPS_LIST_PATH, "list", [])
            self.history = self._read_civil_file(HISTORY_LIST_PATH, "list", [])

            # Load existing conflict records from System/Conflicts/*.record
            self.conflicts = {}
            for entry in sorted(self.backing.listdir(CONFLICTS_DIR)):
                if not entry.endswith(".record"):
                    continue
                cpath = f"{CONFLICTS_DIR}/{entry}"
                try:
                    rec = self._read_civil_file(cpath, "record", None)
                    if isinstance(rec, dict) and rec.get("conflict_id"):
                        self.conflicts[rec["conflict_id"]] = rec
                except (OSError, TypedValueError):
                    continue

            # Ensure root '/' always exists with ino = FUSE_ROOT_ID (1)
            self._ensure_root_object()
            self.reconcile_backing()
            self.flush_metadata()

    def _ensure_root_object(self) -> dict[str, Any]:
        root_oid = self.paths.get("/")
        if root_oid and root_oid in self.objects:
            if self.inodes.get(root_oid) != FUSE_ROOT_ID:
                self.inodes[root_oid] = FUSE_ROOT_ID
                self.ino_to_object[FUSE_ROOT_ID] = root_oid
            return self.objects[root_oid]
        root_oid = self.workspace_meta["workspace_id"]
        st = self.backing.lstat("/")
        obj = {
            "object_id": root_oid,
            "kind": "dir",
            "type_name": None,
            "virtual_path": "/",
            "mode": stat.S_IFDIR | 0o755,
            "uid": st.st_uid,
            "gid": st.st_gid,
            "source_mount_id": None,
            "source_rel_path": None,
            "write_authority": "workspace",
            "last_sync_sha256": None,
            "last_sync_mtime_ns": st.st_mtime_ns,
            "conflict_id": None,
        }
        self.objects[root_oid] = obj
        self.paths["/"] = root_oid
        self.inodes[root_oid] = FUSE_ROOT_ID
        self.ino_to_object[FUSE_ROOT_ID] = root_oid
        return obj

    def flush_metadata(self) -> None:
        with self.lock:
            self._write_civil_file(WORKSPACE_RECORD_PATH, "record", self.workspace_meta)
            self._write_civil_file(OBJECTS_DICT_PATH, "dict", self.objects)
            self._write_civil_file(PATHS_DICT_PATH, "dict", self.paths)
            self._write_civil_file(INODES_DICT_PATH, "dict", self.inodes)
            self._write_civil_file(NEXT_INO_PATH, "u64", self.next_ino)
            self._write_civil_file(RELATIONSHIPS_LIST_PATH, "list", self.relationships)
            self._write_civil_file(HISTORY_LIST_PATH, "list", self.history)

    def _alloc_ino(self, object_id: str) -> int:
        if object_id in self.inodes:
            return self.inodes[object_id]
        ino = self.next_ino
        self.next_ino += 1
        self.inodes[object_id] = ino
        self.ino_to_object[ino] = object_id
        return ino

    # ------------------------------------------------------------------
    # Startup Reconciliation of Literal Files on Disk
    # ------------------------------------------------------------------

    def reconcile_backing(self) -> None:
        """Scan literal files inside backing_root_fd and reconcile with System/objects.dict."""
        with self.lock:
            seen_vpaths: set[str] = {"/"}
            for cur_dir, dirs, files in self.backing.walk("/"):
                for dname in dirs:
                    vpath = f"/{dname}" if cur_dir == "/" else f"{cur_dir}/{dname}"
                    seen_vpaths.add(vpath)
                    st = self.backing.lstat(vpath)
                    self._reconcile_entry(vpath, st, is_dir=True)
                for fname in files:
                    vpath = f"/{fname}" if cur_dir == "/" else f"{cur_dir}/{fname}"
                    seen_vpaths.add(vpath)
                    st = self.backing.lstat(vpath)
                    self._reconcile_entry(vpath, st, is_dir=False)

            # Prune backing-owned objects whose literal files disappeared while unmounted
            stale_oids = [
                oid
                for oid, obj in list(self.objects.items())
                if obj.get("source_mount_id") is None
                and obj.get("kind") != "virtual_dir"
                and obj.get("virtual_path") not in seen_vpaths
            ]
            for oid in stale_oids:
                vpath = self.objects[oid].get("virtual_path")
                if vpath and self.paths.get(vpath) == oid:
                    del self.paths[vpath]
                ino = self.inodes.pop(oid, None)
                if ino is not None:
                    self.ino_to_object.pop(ino, None)
                del self.objects[oid]

    def _reconcile_entry(self, vpath: str, st: os.stat_result, is_dir: bool) -> dict[str, Any]:
        oid = self.paths.get(vpath)
        is_system = vpath == SYSTEM_DIR or vpath.startswith(SYSTEM_DIR + "/")
        if oid and oid in self.objects:
            obj = self.objects[oid]
            self._alloc_ino(oid)
            obj["mode"] = st.st_mode
            obj["uid"] = st.st_uid
            obj["gid"] = st.st_gid
            # Check offline edits on validated typed user files (skip streaming 'file'/'bytes')
            if (
                not is_dir
                and not is_system
                and stat.S_ISREG(st.st_mode)
                and obj.get("type_name")
                and not is_streaming_type(obj.get("type_name"))
            ):
                try:
                    raw = self.backing.read_bytes(vpath)
                    digest = sha256_bytes(raw)
                    if digest != obj.get("last_sync_sha256"):
                        try:
                            res = validate_and_normalize(obj["type_name"], raw)
                            obj["last_sync_sha256"] = digest
                            obj["last_sync_mtime_ns"] = st.st_mtime_ns
                            self._sync_relationships(oid, obj["type_name"], res.value)
                        except TypedValueError as exc:
                            self.record_conflict(
                                object_id=oid,
                                virtual_path=vpath,
                                reason=f"Invalid offline edit for authoritative type .{obj['type_name']}: {exc}",
                                workspace_value=None,
                                external_value=raw,
                            )
                except OSError:
                    pass
            elif not is_dir and not is_system and stat.S_ISREG(st.st_mode):
                # Upgrade legacy untyped files to first-class Civil 'file' type
                if obj.get("type_name") is None:
                    obj["type_name"] = "file"
                if obj.get("type_name") == "file" and not obj.get("mime_type"):
                    sample = b""
                    try:
                        sample = self.backing.read_prefix(vpath, 4096)
                    except OSError:
                        pass
                    obj["mime_type"] = detect_mime_type(os.path.basename(vpath), sample)
                obj["last_sync_mtime_ns"] = st.st_mtime_ns
            self._link_sidecar_relations(oid, vpath)
            return obj

        # Register newly discovered literal file/dir/symlink
        new_oid = str(uuid.uuid4())
        filename = os.path.basename(vpath)
        mime_type = None
        if is_dir:
            kind = "system" if is_system else "dir"
            type_name = None
            digest = None
        elif stat.S_ISLNK(st.st_mode):
            kind = "symlink"
            type_name = None
            digest = None
        else:
            inferred = infer_type_from_filename(filename)
            kind = "system" if is_system else ("typed" if inferred else "file")
            type_name = inferred if (inferred or is_system) else "file"
            if type_name == "file":
                sample = b""
                try:
                    sample = self.backing.read_prefix(vpath, 4096)
                except OSError:
                    pass
                mime_type = detect_mime_type(filename, sample)
            try:
                digest = self.backing.sha256_file(vpath)
            except OSError:
                digest = None

        obj = {
            "object_id": new_oid,
            "kind": kind,
            "type_name": type_name,
            "mime_type": mime_type,
            "virtual_path": vpath,
            "mode": st.st_mode,
            "uid": st.st_uid,
            "gid": st.st_gid,
            "source_mount_id": None,
            "source_rel_path": None,
            "write_authority": "workspace",
            "last_sync_sha256": digest,
            "last_sync_mtime_ns": st.st_mtime_ns,
            "conflict_id": None,
            "sidecar_path": None,
            "sidecar_for": None,
        }
        self.objects[new_oid] = obj
        self.paths[vpath] = new_oid
        self._alloc_ino(new_oid)
        self._link_sidecar_relations(new_oid, vpath)

        if (
            not is_dir
            and not is_system
            and type_name
            and not is_streaming_type(type_name)
            and stat.S_ISREG(st.st_mode)
        ):
            raw = b""
            try:
                raw = self.backing.read_bytes(vpath)
                res = validate_and_normalize(type_name, raw)
                self._sync_relationships(new_oid, type_name, res.value)
            except TypedValueError as exc:
                self.record_conflict(
                    object_id=new_oid,
                    virtual_path=vpath,
                    reason=f"Offline file fails .{type_name} validation: {exc}",
                    workspace_value=None,
                    external_value=raw,
                )
            except OSError:
                pass
        return obj

    def _link_sidecar_relations(self, oid: str, vpath: str) -> None:
        """Link `foo.txt` <-> `foo.txt.cws.dict` when both exist in this workspace."""
        obj = self.objects.get(oid)
        if not obj:
            return
        target_vp = sidecar_target_for(vpath)
        if target_vp:
            target_oid = self.paths.get(target_vp)
            if target_oid and target_oid in self.objects:
                obj["sidecar_for"] = target_oid
                self.objects[target_oid]["sidecar_path"] = vpath
        else:
            sc_vp = sidecar_path_for(vpath)
            sc_oid = self.paths.get(sc_vp)
            if sc_oid and sc_oid in self.objects:
                obj["sidecar_path"] = sc_vp
                self.objects[sc_oid]["sidecar_for"] = oid

    # ------------------------------------------------------------------
    # Object Graph Queries & Mutations
    # ------------------------------------------------------------------

    def get_by_path(self, vpath: str) -> dict[str, Any] | None:
        with self.lock:
            norm = normalize_vpath(vpath)
            oid = self.paths.get(norm)
            return self.objects.get(oid) if oid else None

    def get_by_id(self, object_id: str) -> dict[str, Any] | None:
        with self.lock:
            return self.objects.get(object_id)

    def get_by_ino(self, ino: int) -> dict[str, Any] | None:
        with self.lock:
            oid = self.ino_to_object.get(ino)
            return self.objects.get(oid) if oid else None

    def get_ino(self, object_id: str) -> int:
        with self.lock:
            return self._alloc_ino(object_id)

    def register_object(
        self,
        vpath: str,
        *,
        kind: str,
        type_name: str | None,
        mode: int,
        uid: int | None = None,
        gid: int | None = None,
        source_mount_id: str | None = None,
        source_rel_path: str | None = None,
        write_authority: str = "workspace",
        content_sha256: str | None = None,
        mtime_ns: int | None = None,
        mime_type: str | None = None,
        persist: bool = True,
    ) -> dict[str, Any]:
        with self.lock:
            norm = normalize_vpath(vpath)
            existing_oid = self.paths.get(norm)
            if existing_oid and existing_oid in self.objects:
                obj = self.objects[existing_oid]
                obj["kind"] = kind
                if type_name is not None or obj.get("type_name") is None:
                    obj["type_name"] = type_name
                if mime_type is not None:
                    obj["mime_type"] = mime_type
                obj["mode"] = mode
                obj["source_mount_id"] = source_mount_id
                obj["source_rel_path"] = source_rel_path
                obj["write_authority"] = write_authority
                if content_sha256 is not None:
                    obj["last_sync_sha256"] = content_sha256
                if mtime_ns is not None:
                    obj["last_sync_mtime_ns"] = mtime_ns
                self._alloc_ino(existing_oid)
                self._link_sidecar_relations(existing_oid, norm)
                if persist:
                    self.flush_metadata()
                return obj

            oid = str(uuid.uuid4())
            now_ns = mtime_ns if mtime_ns is not None else time.time_ns()
            obj = {
                "object_id": oid,
                "kind": kind,
                "type_name": type_name,
                "mime_type": mime_type,
                "virtual_path": norm,
                "mode": mode,
                "uid": os.getuid() if uid is None else uid,
                "gid": os.getgid() if gid is None else gid,
                "source_mount_id": source_mount_id,
                "source_rel_path": source_rel_path,
                "write_authority": write_authority,
                "last_sync_sha256": content_sha256,
                "last_sync_mtime_ns": now_ns,
                "conflict_id": None,
                "sidecar_path": None,
                "sidecar_for": None,
            }
            self.objects[oid] = obj
            self.paths[norm] = oid
            self._alloc_ino(oid)
            self._link_sidecar_relations(oid, norm)
            self._record_history(oid, "create", {"path": norm, "type": type_name})
            if persist:
                self.flush_metadata()
            return obj

    def update_object_stream_meta(
        self,
        object_id: str,
        *,
        size: int,
        mtime_ns: int,
        mode: int | None = None,
        sha256_hex: str | None = None,
        mime_type: str | None = None,
        persist: bool = True,
    ) -> None:
        """Update metadata for a streamed 'file' or 'bytes' object without holding full bytes."""
        with self.lock:
            obj = self.objects.get(object_id)
            if not obj:
                return
            obj["last_sync_sha256"] = sha256_hex
            obj["last_sync_mtime_ns"] = mtime_ns
            if mode is not None:
                obj["mode"] = mode
            if mime_type is not None:
                obj["mime_type"] = mime_type
            self._record_history(object_id, "write", {"path": obj["virtual_path"], "bytes": size})
            if persist:
                self.flush_metadata()

    def update_object_content_meta(
        self,
        object_id: str,
        *,
        raw_bytes: bytes,
        parsed_value: Any = None,
        mtime_ns: int | None = None,
        mode: int | None = None,
        clear_conflict: bool = False,
        persist: bool = True,
    ) -> None:
        with self.lock:
            obj = self.objects.get(object_id)
            if not obj:
                return
            obj["last_sync_sha256"] = sha256_bytes(raw_bytes)
            obj["last_sync_mtime_ns"] = mtime_ns if mtime_ns is not None else time.time_ns()
            if mode is not None:
                obj["mode"] = mode
            if clear_conflict and obj.get("conflict_id"):
                cid = obj["conflict_id"]
                obj["conflict_id"] = None
                self._delete_conflict_file(cid)
            if obj.get("type_name") and parsed_value is not None:
                self._sync_relationships(object_id, obj["type_name"], parsed_value)
            self._record_history(object_id, "write", {"path": obj["virtual_path"], "bytes": len(raw_bytes)})
            if persist:
                self.flush_metadata()

    def move_object_path(
        self, old_vpath: str, new_vpath: str, *, persist: bool = True
    ) -> dict[str, Any] | None:
        """Move an object (and any descendants if a directory) preserving object_id & ino."""
        with self.lock:
            old_norm = normalize_vpath(old_vpath)
            new_norm = normalize_vpath(new_vpath)
            oid = self.paths.get(old_norm)
            if not oid or oid not in self.objects:
                return None

            # Update descendants if directory
            prefix = old_norm + "/"
            affected = [
                (p, child_oid)
                for p, child_oid in list(self.paths.items())
                if p == old_norm or p.startswith(prefix)
            ]
            for p, child_oid in affected:
                del self.paths[p]
            for p, child_oid in affected:
                suffix = p[len(old_norm) :]
                updated = new_norm + suffix
                self.paths[updated] = child_oid
                if child_oid in self.objects:
                    self.objects[child_oid]["virtual_path"] = updated

            self._record_history(oid, "rename", {"from": old_norm, "to": new_norm})
            if persist:
                self.flush_metadata()
            return self.objects[oid]

    def remove_object(self, vpath: str, *, persist: bool = True) -> None:
        with self.lock:
            norm = normalize_vpath(vpath)
            oid = self.paths.pop(norm, None)
            if not oid:
                return
            obj = self.objects.pop(oid, None)
            ino = self.inodes.pop(oid, None)
            if ino is not None:
                self.ino_to_object.pop(ino, None)
            if obj and obj.get("conflict_id"):
                self._delete_conflict_file(obj["conflict_id"])
            if obj and obj.get("sidecar_for"):
                t_obj = self.objects.get(obj["sidecar_for"])
                if t_obj and t_obj.get("sidecar_path") == norm:
                    t_obj["sidecar_path"] = None
            if obj and obj.get("sidecar_path"):
                sc_oid = self.paths.get(obj["sidecar_path"])
                if sc_oid and sc_oid in self.objects:
                    self.objects[sc_oid]["sidecar_for"] = None
            self.relationships = [r for r in self.relationships if r.get("subject_id") != oid]
            self._record_history(oid, "delete", {"path": norm})
            if persist:
                self.flush_metadata()

    def remove_mount_objects(self, mount_id: str, *, persist: bool = True) -> None:
        """Drop virtual object tracking for an unbound mount without touching external files."""
        with self.lock:
            to_drop = [
                oid
                for oid, obj in list(self.objects.items())
                if obj.get("source_mount_id") == mount_id
            ]
            for oid in to_drop:
                obj = self.objects.pop(oid)
                vpath = obj.get("virtual_path")
                if vpath and self.paths.get(vpath) == oid:
                    del self.paths[vpath]
                ino = self.inodes.pop(oid, None)
                if ino is not None:
                    self.ino_to_object.pop(ino, None)
            if persist:
                self.flush_metadata()

    # ------------------------------------------------------------------
    # Relationships (.ref edges) & History
    # ------------------------------------------------------------------

    def _sync_relationships(self, subject_id: str, type_name: str, parsed_value: Any) -> None:
        targets = extract_ref_targets(type_name, parsed_value)
        self.relationships = [
            r for r in self.relationships if not (r.get("subject_id") == subject_id and r.get("predicate") == "ref")
        ]
        now = _now_iso()
        for target in targets:
            self.relationships.append(
                {
                    "rel_id": str(uuid.uuid4()),
                    "subject_id": subject_id,
                    "predicate": "ref",
                    "target_ref": target,
                    "created_at": now,
                }
            )

    def get_relationships_for(self, object_id: str) -> list[dict[str, Any]]:
        with self.lock:
            return [
                r
                for r in self.relationships
                if r.get("subject_id") == object_id
                or r.get("target_ref") == object_id
                or r.get("target_ref", "").endswith("/" + object_id)
            ]

    def _record_history(self, object_id: str | None, op: str, details: dict[str, Any]) -> None:
        self.history.append(
            {
                "ts": _now_iso(),
                "object_id": object_id,
                "op": op,
                "details": details,
            }
        )
        if len(self.history) > MAX_HISTORY_EVENTS:
            self.history = self.history[-MAX_HISTORY_EVENTS:]

    # ------------------------------------------------------------------
    # Conflicts (stored as System/Conflicts/<conflict_id>.record)
    # ------------------------------------------------------------------

    def record_conflict(
        self,
        *,
        object_id: str,
        virtual_path: str,
        reason: str,
        workspace_value: bytes | None,
        external_value: bytes | None,
        source_path: str | None = None,
    ) -> dict[str, Any]:
        with self.lock:
            obj = self.objects.get(object_id)
            # Reuse existing conflict_id on this object if already conflicted
            cid = (obj.get("conflict_id") if obj else None) or uuid.uuid4().hex[:12]
            rec = {
                "conflict_id": cid,
                "workspace": self.name,
                "object_id": object_id,
                "virtual_path": normalize_vpath(virtual_path),
                "source_path": source_path,
                "reason": reason,
                "workspace_value": (
                    workspace_value.decode("utf-8", errors="replace")
                    if workspace_value is not None
                    else None
                ),
                "external_value": (
                    external_value.decode("utf-8", errors="replace")
                    if external_value is not None
                    else None
                ),
                "detected_at": _now_iso(),
                "resolved": False,
            }
            self.conflicts[cid] = rec
            if obj:
                obj["conflict_id"] = cid
            cpath = f"{CONFLICTS_DIR}/{cid}.record"
            self._write_civil_file(cpath, "record", rec, mode=0o644)
            # Ensure conflict file itself is tracked in paths/objects
            st = self.backing.lstat(cpath)
            self.register_object(
                cpath,
                kind="system",
                type_name="record",
                mode=st.st_mode,
                uid=st.st_uid,
                gid=st.st_gid,
                content_sha256=sha256_bytes(self.backing.read_bytes(cpath)),
                mtime_ns=st.st_mtime_ns,
                persist=False,
            )
            self._record_history(object_id, "conflict", {"conflict_id": cid, "reason": reason})
            self.flush_metadata()
            return rec

    def _delete_conflict_file(self, conflict_id: str) -> None:
        self.conflicts.pop(conflict_id, None)
        cpath = f"{CONFLICTS_DIR}/{conflict_id}.record"
        try:
            self.backing.unlink(cpath)
        except OSError:
            pass
        oid = self.paths.pop(cpath, None)
        if oid:
            self.objects.pop(oid, None)
            ino = self.inodes.pop(oid, None)
            if ino is not None:
                self.ino_to_object.pop(ino, None)

    def clear_conflict(self, conflict_id: str) -> dict[str, Any] | None:
        with self.lock:
            rec = self.conflicts.get(conflict_id)
            if not rec:
                return None
            oid = rec.get("object_id")
            if oid and oid in self.objects and self.objects[oid].get("conflict_id") == conflict_id:
                self.objects[oid]["conflict_id"] = None
            self._delete_conflict_file(conflict_id)
            self._record_history(oid, "resolve_conflict", {"conflict_id": conflict_id})
            self.flush_metadata()
            return rec

    def list_conflicts(self) -> list[dict[str, Any]]:
        with self.lock:
            return list(self.conflicts.values())
