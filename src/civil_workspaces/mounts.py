"""In-workspace mount registry (System/Mounts/) with validation, preview, and authority checks.

Supports Civil `.record` / `.dict` JSON mount definitions as well as simple `key: value`
`.mount` files (matching the brief's `virtual: /foo/bar` / `source: ~/Documents/...` syntax).
"""

from __future__ import annotations

import errno
import json
import os
import stat
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

from .backing import BackingDir, normalize_vpath
from .store import MOUNTS_DIR, SYSTEM_DIR, WorkspaceStore
from .types import TypedValueError, validate_and_normalize

VALID_ADAPTERS = frozenset({"filesystem", "workspace"})
VALID_PERMISSIONS = frozenset({"rw", "ro"})
VALID_ON_RENAME = frozenset({"propagate", "detach", "forbid"})
VALID_ON_DELETE = frozenset({"propagate", "untrack", "forbid"})
VALID_WRITE_AUTHORITIES = frozenset({"workspace", "source", "shared"})
VALID_CONFLICT_POLICIES = frozenset(
    {"fail_on_conflict", "keep_both", "source_wins", "workspace_wins"}
)


class MountValidationError(ValueError):
    errno_code: int = errno.EINVAL


@dataclass
class MountSpec:
    mount_id: str
    def_filename: str
    virtual: str
    source: str
    source_expanded: str
    adapter: str = "filesystem"
    permissions: str = "rw"
    on_rename: str = "propagate"
    on_delete: str = "propagate"
    write_authority: str = "workspace"
    conflict_policy: str = "fail_on_conflict"
    explicit_conflict_policy: bool = False

    def to_record(self) -> dict[str, Any]:
        return {
            "mount_id": self.mount_id,
            "virtual": self.virtual,
            "source": self.source,
            "adapter": self.adapter,
            "permissions": self.permissions,
            "on_rename": self.on_rename,
            "on_delete": self.on_delete,
            "write_authority": self.write_authority,
            "conflict_policy": self.conflict_policy,
        }


@dataclass
class MountPreview:
    valid: bool
    def_filename: str
    virtual: str | None = None
    source_expanded: str | None = None
    adapter: str | None = None
    permissions: str | None = None
    write_authority: str | None = None
    conflict_policy: str | None = None
    source_exists: bool = False
    source_entry_count: int = 0
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    shadowed_workspace_paths: list[str] = field(default_factory=list)
    cross_workspace_overlaps: list[dict[str, Any]] = field(default_factory=list)

    def to_record(self) -> dict[str, Any]:
        return asdict(self)


def is_mount_def_filename(filename: str) -> bool:
    if filename.startswith(".") or filename.endswith(".preview.record") or filename.endswith(".preview"):
        return False
    if filename.endswith(".staged"):
        return False
    return filename.endswith((".mount", ".record", ".dict"))


def is_staged_mount_filename(filename: str) -> bool:
    return filename.endswith((".mount.staged", ".record.staged", ".dict.staged"))


def parse_mount_raw(def_filename: str, raw: bytes) -> MountSpec:
    """Parse either JSON (.record/.dict) or simple `key: value` (.mount) mount syntax."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise MountValidationError(f"Mount definition must be UTF-8: {exc}") from exc

    stripped = text.strip()
    if not stripped:
        raise MountValidationError("Empty mount definition")

    data: dict[str, Any] = {}
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise MountValidationError(f"Invalid JSON in mount definition: {exc}") from exc
        if not isinstance(parsed, dict):
            raise MountValidationError("Mount definition JSON must be an object")
        data = parsed
    else:
        for lineno, line in enumerate(stripped.splitlines(), start=1):
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            if ":" not in s:
                raise MountValidationError(f"Line {lineno}: expected 'key: value', got {s!r}")
            k, v = s.split(":", 1)
            key = k.strip()
            val = v.strip()
            if (val.startswith('"') and val.endswith('"')) or (
                val.startswith("'") and val.endswith("'")
            ):
                val = val[1:-1]
            data[key] = val

    virtual_raw = data.get("virtual")
    source_raw = data.get("source")
    if not isinstance(virtual_raw, str) or not virtual_raw.strip():
        raise MountValidationError("Mount definition requires 'virtual' path (e.g. /foo/bar)")
    if not isinstance(source_raw, str) or not source_raw.strip():
        raise MountValidationError("Mount definition requires 'source' path")

    virtual = normalize_vpath(virtual_raw.strip())
    if virtual == "/" or virtual == SYSTEM_DIR or virtual.startswith(SYSTEM_DIR + "/"):
        raise MountValidationError(f"Mount target {virtual!r} cannot be '/' or inside '/System'")

    adapter = str(data.get("adapter", "filesystem")).strip().lower()
    if adapter not in VALID_ADAPTERS:
        raise MountValidationError(
            f"Unsupported adapter {adapter!r}; expected one of {sorted(VALID_ADAPTERS)}"
        )

    permissions = str(data.get("permissions", "rw")).strip().lower()
    if permissions not in VALID_PERMISSIONS:
        raise MountValidationError(
            f"Invalid permissions {permissions!r}; expected 'rw' or 'ro'"
        )

    on_rename = str(data.get("on_rename", "propagate")).strip().lower()
    if on_rename not in VALID_ON_RENAME:
        raise MountValidationError(
            f"Invalid on_rename {on_rename!r}; expected one of {sorted(VALID_ON_RENAME)}"
        )

    on_delete = str(data.get("on_delete", "propagate")).strip().lower()
    if on_delete not in VALID_ON_DELETE:
        raise MountValidationError(
            f"Invalid on_delete {on_delete!r}; expected one of {sorted(VALID_ON_DELETE)}"
        )

    write_authority = str(data.get("write_authority", "workspace")).strip().lower()
    if write_authority not in VALID_WRITE_AUTHORITIES:
        raise MountValidationError(
            f"Invalid write_authority {write_authority!r}; expected one of {sorted(VALID_WRITE_AUTHORITIES)}"
        )

    explicit_cp = "conflict_policy" in data and bool(str(data["conflict_policy"]).strip())
    conflict_policy = str(data.get("conflict_policy", "fail_on_conflict")).strip().lower()
    if conflict_policy not in VALID_CONFLICT_POLICIES:
        raise MountValidationError(
            f"Invalid conflict_policy {conflict_policy!r}; expected one of {sorted(VALID_CONFLICT_POLICIES)}"
        )
    if write_authority == "shared" and not explicit_cp:
        raise MountValidationError(
            "write_authority 'shared' requires an explicit conflict_policy "
            "(fail_on_conflict, keep_both, source_wins, or workspace_wins)"
        )

    source_str = source_raw.strip()
    source_expanded = (
        os.path.realpath(os.path.expanduser(source_str))
        if adapter == "filesystem"
        else source_str
    )

    mount_id = str(data.get("mount_id") or def_filename)
    return MountSpec(
        mount_id=mount_id,
        def_filename=def_filename,
        virtual=virtual,
        source=source_str,
        source_expanded=source_expanded,
        adapter=adapter,
        permissions=permissions,
        on_rename=on_rename,
        on_delete=on_delete,
        write_authority=write_authority,
        conflict_policy=conflict_policy,
        explicit_conflict_policy=explicit_cp,
    )


def paths_overlap(a: str, b: str) -> bool:
    a_norm = os.path.normpath(os.path.abspath(a)).rstrip("/") or "/"
    b_norm = os.path.normpath(os.path.abspath(b)).rstrip("/") or "/"
    return (
        a_norm == b_norm
        or a_norm.startswith(b_norm + "/")
        or b_norm.startswith(a_norm + "/")
    )


def virtual_paths_overlap(a: str, b: str) -> bool:
    a_n = normalize_vpath(a)
    b_n = normalize_vpath(b)
    return a_n == b_n or a_n.startswith(b_n + "/") or b_n.startswith(a_n + "/")


class MountRegistry:
    """Manages active mounts declared in `<workspace>/System/Mounts/`."""

    def __init__(
        self,
        workspace_name: str,
        backing: BackingDir,
        store: WorkspaceStore,
        cross_workspace_check: Callable[[str, MountSpec], list[dict[str, Any]]] | None = None,
    ) -> None:
        self.workspace_name = workspace_name
        self.backing = backing
        self.store = store
        self.cross_workspace_check = cross_workspace_check
        self.mounts: dict[str, MountSpec] = {}  # def_filename -> MountSpec
        self.load_all()

    def load_all(self) -> None:
        self.mounts.clear()
        if not self.backing.exists(MOUNTS_DIR):
            return
        for fname in sorted(self.backing.listdir(MOUNTS_DIR)):
            if not is_mount_def_filename(fname):
                continue
            vpath = f"{MOUNTS_DIR}/{fname}"
            try:
                raw = self.backing.read_bytes(vpath)
                preview, spec = self.validate_and_preview(fname, raw)
                if preview.valid and spec is not None:
                    self.mounts[fname] = spec
            except (OSError, MountValidationError):
                continue

    def _find_shadowed_backing_paths(self, virtual_prefix: str) -> list[str]:
        """Return any Workspace-owned files/non-empty dirs at or under virtual_prefix."""
        shadowed: list[str] = []
        if not self.backing.exists(virtual_prefix):
            return shadowed
        st = self.backing.lstat(virtual_prefix)
        if not stat.S_ISDIR(st.st_mode):
            shadowed.append(virtual_prefix)
            return shadowed
        for cur, dirs, files in self.backing.walk(virtual_prefix):
            for f in files:
                shadowed.append(f"{cur}/{f}")
            for d in dirs:
                # Only treat non-empty or explicit leaf dirs as shadowed
                dpath = f"{cur}/{d}"
                if not self.backing.listdir(dpath):
                    shadowed.append(dpath)
        return shadowed

    def validate_and_preview(
        self, def_filename: str, raw: bytes
    ) -> tuple[MountPreview, MountSpec | None]:
        """Validate a mount spec and compute its non-destructive impact preview."""
        preview = MountPreview(valid=False, def_filename=def_filename)
        try:
            spec = parse_mount_raw(def_filename, raw)
        except MountValidationError as exc:
            preview.errors.append(str(exc))
            return preview, None

        preview.virtual = spec.virtual
        preview.source_expanded = spec.source_expanded
        preview.adapter = spec.adapter
        preview.permissions = spec.permissions
        preview.write_authority = spec.write_authority
        preview.conflict_policy = spec.conflict_policy

        # Prevent mounting the workspace onto itself or its own parent
        if spec.adapter == "filesystem" and paths_overlap(
            spec.source_expanded, self.backing.root_path
        ):
            preview.errors.append(
                f"Source path {spec.source_expanded!r} overlaps workspace directory "
                f"{self.backing.root_path!r} (recursive mount forbidden)"
            )

        # Check intra-workspace virtual prefix overlaps
        for existing_name, existing in self.mounts.items():
            if existing_name == def_filename:
                continue
            if virtual_paths_overlap(spec.virtual, existing.virtual):
                preview.errors.append(
                    f"Virtual target {spec.virtual!r} overlaps existing mount "
                    f"{existing.virtual!r} ({existing_name})"
                )

        # Ensure mount does not silently shadow existing Workspace-owned files
        shadowed = self._find_shadowed_backing_paths(spec.virtual)
        if shadowed:
            preview.shadowed_workspace_paths = shadowed[:20]
            preview.errors.append(
                f"Virtual target {spec.virtual!r} would shadow {len(shadowed)} existing "
                f"Workspace-owned path(s) (e.g. {shadowed[0]}); move or remove them first"
            )

        # Source inspection for filesystem adapter
        if spec.adapter == "filesystem":
            if os.path.exists(spec.source_expanded):
                if not os.path.isdir(spec.source_expanded):
                    preview.errors.append(
                        f"Filesystem mount source {spec.source_expanded!r} exists but is not a directory"
                    )
                else:
                    preview.source_exists = True
                    try:
                        preview.source_entry_count = len(os.listdir(spec.source_expanded))
                    except OSError:
                        preview.source_entry_count = 0
            else:
                preview.source_exists = False
                preview.warnings.append(
                    f"Source directory {spec.source_expanded!r} does not exist yet; "
                    f"it will be created on first write (if rw) or appear empty"
                )

        # Cross-workspace write authority guard
        if self.cross_workspace_check is not None:
            overlaps = self.cross_workspace_check(self.workspace_name, spec)
            if overlaps:
                preview.cross_workspace_overlaps = overlaps
                for ov in overlaps:
                    if ov.get("blocking"):
                        preview.errors.append(ov["message"])
                    else:
                        preview.warnings.append(ov["message"])

        preview.valid = len(preview.errors) == 0
        return preview, (spec if preview.valid else None)

    def apply_mount_definition(self, def_filename: str, raw: bytes) -> MountSpec:
        """Validate and activate a mount definition, raising MountValidationError on failure."""
        preview, spec = self.validate_and_preview(def_filename, raw)
        if not preview.valid or spec is None:
            raise MountValidationError("; ".join(preview.errors))
        if spec.adapter == "filesystem" and spec.permissions == "rw":
            os.makedirs(spec.source_expanded, exist_ok=True)
        old = self.mounts.get(def_filename)
        if old and old.virtual != spec.virtual:
            self.store.remove_mount_objects(old.mount_id)
        self.mounts[def_filename] = spec
        return spec

    def stage_preview(self, staged_filename: str, raw: bytes) -> MountPreview:
        """Validate a *.staged mount file and write its sibling .preview.record."""
        base_name = staged_filename[: -len(".staged")]
        preview, _ = self.validate_and_preview(base_name, raw)
        preview_name = f"{base_name}.preview.record"
        preview_vpath = f"{MOUNTS_DIR}/{preview_name}"
        canon = validate_and_normalize(
            "record", (json.dumps(preview.to_record(), indent=2, sort_keys=True) + "\n").encode("utf-8")
        ).canonical_bytes
        self.backing.write_atomic(preview_vpath, canon, mode=0o644)
        return preview

    def remove_mount_definition(self, def_filename: str) -> MountSpec | None:
        spec = self.mounts.get(def_filename)
        if not spec:
            return None
        # Refuse silent removal if unresolved conflicts exist on this mount
        active_conflicts = [
            c
            for c in self.store.list_conflicts()
            if c.get("virtual_path", "").startswith(spec.virtual + "/")
            or c.get("virtual_path") == spec.virtual
        ]
        if active_conflicts:
            raise MountValidationError(
                f"Cannot remove mount {def_filename!r} while {len(active_conflicts)} "
                f"unresolved conflict(s) exist under {spec.virtual}; resolve them first"
            )
        del self.mounts[def_filename]
        self.store.remove_mount_objects(spec.mount_id)
        return spec

    def resolve(self, vpath: str) -> tuple[MountSpec, str] | None:
        """If vpath falls on or beneath an active mount, return (spec, rel_path_inside_source)."""
        norm = normalize_vpath(vpath)
        best: MountSpec | None = None
        for spec in self.mounts.values():
            if norm == spec.virtual or norm.startswith(spec.virtual + "/"):
                if best is None or len(spec.virtual) > len(best.virtual):
                    best = spec
        if best is None:
            return None
        rel = norm[len(best.virtual) :].lstrip("/")
        return best, rel

    def virtual_children_of(self, dir_vpath: str) -> list[str]:
        """Return synthetic intermediate or mount-root child names needed inside dir_vpath."""
        norm = normalize_vpath(dir_vpath)
        prefix = "/" if norm == "/" else norm + "/"
        children: set[str] = set()
        for spec in self.mounts.values():
            if spec.virtual.startswith(prefix):
                remainder = spec.virtual[len(prefix) :]
                if remainder:
                    children.add(remainder.split("/", 1)[0])
        return sorted(children)

    def is_virtual_ancestor(self, vpath: str) -> bool:
        """Return True if vpath is an intermediate ancestor dir of an active mount."""
        norm = normalize_vpath(vpath)
        if norm == "/":
            return False
        prefix = norm + "/"
        return any(spec.virtual.startswith(prefix) for spec in self.mounts.values())
