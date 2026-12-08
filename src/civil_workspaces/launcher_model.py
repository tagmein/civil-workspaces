"""Core state, session isolation, .chain/.block component model, and recents registry for Civil Launcher."""

from __future__ import annotations

import copy
import dataclasses
import datetime as dt
import decimal
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from typing import Any, Callable

from .types import (
    INT_BOUNDS,
    TypedValueError,
    infer_type_from_filename,
    parse_type_spec,
    validate_and_normalize,
)

LOCK_ROOT = "/tmp/civil-launcher-locks"
LAUNCHER_RECENTS_REL = os.path.join("System", "launcher_recents.list")
MAX_RECENT_LAUNCHES = 50
CWAPP_SUFFIX = ".cwapp"
RUNNABLE_FOLDER_MARKERS: tuple[str, ...] = (
    "View.chain",
    "UI.chain",
    "view.chain.dict",
    "view.dict",
    "rules.dict",
    "Rules",
)

_PLACEHOLDER_RE = re.compile(r"\{([^{}]+)\}")
_SESSION_NUM_RE = re.compile(r"^session(\d+)$")


def is_runnable_civil_folder(path: str | None) -> bool:
    """Return True if path is an existing directory containing Civil UI or rules markers."""
    if not path or not os.path.isdir(path):
        return False
    return any(os.path.exists(os.path.join(path, marker)) for marker in RUNNABLE_FOLDER_MARKERS)


def clean_app_stem(name: str) -> str:
    """Strip trailing .cwapp suffix for clean display titles."""
    stem = name
    if stem.endswith(CWAPP_SUFFIX) and len(stem) > len(CWAPP_SUFFIX):
        stem = stem[: -len(CWAPP_SUFFIX)]
    return stem or name


def is_packed_cwapp(path: str | None) -> bool:
    """Return True if path is an existing packed ZIP-format .cwapp archive."""
    if not path:
        return False
    abs_p = os.path.abspath(os.path.expanduser(path))
    if not (os.path.isfile(abs_p) and abs_p.endswith(CWAPP_SUFFIX)):
        return False
    try:
        return zipfile.is_zipfile(abs_p)
    except OSError:
        return False

STYLE_FILE_STEMS: frozenset[str] = frozenset(
    {
        "gap",
        "padding",
        "padding_x",
        "padding_y",
        "bg",
        "color",
        "radius",
        "border_color",
        "border_width",
        "font_size",
        "font_weight",
        "font_family",
        "italic",
        "strikethrough",
        "strikethrough_when",
        "align",
        "justify",
        "text_align",
        "expand",
        "width",
        "height",
    }
)


def _natural_sort_key(name: str) -> list[tuple[int, int | str]]:
    parts = re.split(r"(\d+)", name)
    return [(0, int(p)) if p.isdigit() else (1, p) for p in parts if p]


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def format_civil_text(value: Any) -> str:
    """Format a validated Civil value for display inside UI templates."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dt.date, dt.time, dt.datetime)):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return format(value, "f") if "E" not in str(value) and "e" not in str(value) else str(value)
    if isinstance(value, (list, dict)):
        return json.dumps(value)
    return str(value)


def _encode_value_for_type(type_name: str | None, value: Any) -> bytes:
    if isinstance(value, bytes):
        return value
    if type_name is None:
        if isinstance(value, (dict, list)):
            return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8")
        return str(value).encode("utf-8")

    base, _ = parse_type_spec(type_name)
    if base == "str":
        return ("" if value is None else str(value)).encode("utf-8")
    if base == "bool":
        if isinstance(value, str):
            return value.strip().encode("utf-8")
        return b"1" if bool(value) else b"0"
    if base in INT_BOUNDS:
        return f"{int(value)}\n".encode("utf-8")
    if base in ("f32", "f64", "dec"):
        return f"{value}\n".encode("utf-8")
    if base in ("date", "time", "datetime"):
        if hasattr(value, "isoformat"):
            txt = value.isoformat()
            if txt.endswith("+00:00"):
                txt = txt[:-6] + "Z"
            return (txt + "\n").encode("utf-8")
        return (str(value).strip() + "\n").encode("utf-8")
    if base in ("list", "set", "dict", "record"):
        return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8")
    if base == "ref" and isinstance(value, dict):
        return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8")
    return (str(value).strip() + "\n").encode("utf-8")


def _parse_civil_bytes(path: str, raw: bytes) -> Any:
    fname = os.path.basename(path)
    tname = infer_type_from_filename(fname)
    if tname is not None:
        return validate_and_normalize(tname, raw).value
    # Plain .chain / .block / JSON files
    text = raw.decode("utf-8", errors="replace").strip()
    if text.startswith("{") or text.startswith("["):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
    return raw.decode("utf-8", errors="replace")


@dataclass
class RenderContext:
    """Contextual bindings active while evaluating a UI node or rule expression."""

    app_dir: str
    session_dir: str
    item: Any = None
    item_name: str | None = None
    item_index: int | None = None
    props: dict[str, Any] = field(default_factory=dict)
    local_vars: dict[str, Any] = field(default_factory=dict)

    def with_item(self, item: Any, item_name: str | None = None, item_index: int | None = None) -> "RenderContext":
        return RenderContext(
            app_dir=self.app_dir,
            session_dir=self.session_dir,
            item=item,
            item_name=item_name,
            item_index=item_index,
            props=self.props,
            local_vars=self.local_vars,
        )

    def with_props(self, merged_props: dict[str, Any]) -> "RenderContext":
        return RenderContext(
            app_dir=self.app_dir,
            session_dir=self.session_dir,
            item=self.item,
            item_name=self.item_name,
            item_index=self.item_index,
            props=merged_props,
            local_vars=self.local_vars,
        )

    def with_vars(self, new_vars: dict[str, Any]) -> "RenderContext":
        combined = dict(self.local_vars)
        combined.update(new_vars)
        return RenderContext(
            app_dir=self.app_dir,
            session_dir=self.session_dir,
            item=self.item,
            item_name=self.item_name,
            item_index=self.item_index,
            props=self.props,
            local_vars=combined,
        )


@dataclass(frozen=True)
class WindowConfig:
    title: str
    width: int
    height: int
    resizable: bool
    session_mode: str


@dataclass(frozen=True)
class SessionSummary:
    session_id: str
    session_dir: str
    subtitle: str
    active_pid: int
    in_use_by_other: bool
    is_current: bool


@dataclass(frozen=True)
class RecentLaunchEntry:
    workspace: str
    workspace_path: str
    virtual_path: str
    host_path: str
    title: str
    session_mode: str
    last_launched_at: str
    launch_count: int


@dataclass
class StyleSpec:
    """Minimalist Civil style subset covering layout, spacing, color, borders, and typography."""

    gap: int = 8
    padding: int = 0
    padding_x: int | None = None
    padding_y: int | None = None
    bg: str | None = None
    color: str | None = None
    radius: int = 0
    border_color: str | None = None
    border_width: int = 0
    font_size: int | None = None
    font_weight: str | None = None
    font_family: str | None = None
    italic: bool = False
    strikethrough: bool = False
    strikethrough_when: str | dict[str, Any] | None = None
    align: str = "fill"  # fill | start | center | end
    justify: str = "start"  # start | center | end
    text_align: str = "left"  # left | center | right
    expand: bool = False
    width: int | None = None
    height: int | None = None

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "StyleSpec":
        kwargs: dict[str, Any] = {}
        for f in dataclasses.fields(cls):
            if f.name in raw and raw[f.name] is not None:
                kwargs[f.name] = raw[f.name]
        return cls(**kwargs)


@dataclass
class ChainNode:
    """Universal stack/group/repeater container (.chain)."""

    node_id: str
    direction: str = "vertical"
    for_each: str | None = None
    empty_text: str | None = None
    scroll: bool = False
    visible_when: Any = None
    use: str | None = None
    props: dict[str, Any] = field(default_factory=dict)
    style: StyleSpec = field(default_factory=StyleSpec)
    raw_style: dict[str, Any] = field(default_factory=dict)
    raw_fields: dict[str, Any] = field(default_factory=dict)
    children: list["ChainNode | BlockNode"] = field(default_factory=list)


@dataclass
class BlockNode:
    """Atomic UI leaf or 2D canvas (.block)."""

    node_id: str
    kind: str = "text"  # text | button | checkbox | input | number | canvas | spacer
    text: str = ""
    bind: str | None = None
    placeholder: str = ""
    action: str | None = None
    action_args: dict[str, Any] = field(default_factory=dict)
    on_submit: str | None = None
    logical_width: int = 660
    logical_height: int = 480
    min_value: float = 0.0
    max_value: float = 1_000_000.0
    step: float = 1.0
    visible_when: Any = None
    use: str | None = None
    props: dict[str, Any] = field(default_factory=dict)
    style: StyleSpec = field(default_factory=StyleSpec)
    raw_style: dict[str, Any] = field(default_factory=dict)
    raw_fields: dict[str, Any] = field(default_factory=dict)


class StateTree:
    """Cached, FUSE-safe Civil file reader/writer with optional debounced writes and self-write tracking."""

    def __init__(self, app_dir: str, session_dir: str | None = None) -> None:
        self.app_dir = os.path.abspath(os.path.expanduser(app_dir))
        self.session_dir = os.path.abspath(os.path.expanduser(session_dir or self.app_dir))
        self._cache: dict[str, Any] = {}
        self._disk_bytes: dict[str, bytes] = {}
        self._last_written: dict[str, tuple[bytes, float]] = {}
        self._pending_writes: dict[str, tuple[bytes, float]] = {}

    def default_context(self) -> RenderContext:
        return RenderContext(app_dir=self.app_dir, session_dir=self.session_dir)

    def _confine_path(self, abs_path: str) -> str:
        norm = os.path.abspath(abs_path)
        root = self.app_dir.rstrip("/")
        if norm != root and not norm.startswith(root + "/"):
            raise ValueError(f"Path {norm!r} escapes app root {self.app_dir!r}")
        return norm

    def _expand_path_tokens(self, expr: str, ctx: RenderContext) -> str:
        current = expr
        for _ in range(8):
            if "{" not in current:
                break

            def _sub(match: re.Match[str]) -> str:
                inner = match.group(1).strip()
                val = self.read_ref(inner, ctx, default="")
                txt = format_civil_text(val)
                return txt.strip()

            updated = _PLACEHOLDER_RE.sub(_sub, current)
            if updated == current:
                break
            current = updated
        return current

    def resolve_fs_path(self, expr_path: str, ctx: RenderContext | None = None) -> str:
        """Resolve an expression path ($app/..., $session/..., $item/...) to a confined host path."""
        active_ctx = ctx or self.default_context()
        expanded = self._expand_path_tokens(expr_path.strip(), active_ctx)
        if expanded == "$app":
            return self.app_dir
        if expanded.startswith("$app/"):
            rel = expanded[len("$app/") :].lstrip("/")
            return self._confine_path(os.path.join(self.app_dir, rel))
        if expanded == "$session":
            return self.session_dir
        if expanded.startswith("$session/"):
            rel = expanded[len("$session/") :].lstrip("/")
            return self._confine_path(os.path.join(self.session_dir, rel))
        if expanded == "$item" and isinstance(active_ctx.item, str):
            return self._confine_path(active_ctx.item)
        if expanded.startswith("$item/") and isinstance(active_ctx.item, str):
            rel = expanded[len("$item/") :].lstrip("/")
            return self._confine_path(os.path.join(active_ctx.item, rel))
        if os.path.isabs(expanded):
            return self._confine_path(expanded)
        return self._confine_path(os.path.join(self.app_dir, expanded.lstrip("/")))

    def read_file_value(self, host_path: str, default: Any = None) -> Any:
        abs_path = self._confine_path(host_path)
        if abs_path in self._cache:
            return copy.deepcopy(self._cache[abs_path])
        if not os.path.isfile(abs_path):
            return default
        try:
            with open(abs_path, "rb") as fh:
                raw = fh.read()
        except OSError:
            return default
        try:
            val = _parse_civil_bytes(abs_path, raw)
        except (TypedValueError, UnicodeDecodeError):
            return default
        self._cache[abs_path] = val
        self._disk_bytes[abs_path] = raw
        return copy.deepcopy(val)

    def read_ref(self, ref_expr: str, ctx: RenderContext | None = None, default: Any = None) -> Any:
        """Read either a virtual binding ($props/..., $var/..., $item/@name) or a Civil file path."""
        active_ctx = ctx or self.default_context()
        expr = self._expand_path_tokens(ref_expr.strip(), active_ctx)

        if expr.startswith("$var/"):
            key = expr[len("$var/") :]
            return copy.deepcopy(self._lookup_nested(active_ctx.local_vars, key, default))

        if expr.startswith("$props/"):
            key = expr[len("$props/") :]
            raw_prop = self._lookup_nested(active_ctx.props, key, default)
            if isinstance(raw_prop, str) and "{" in raw_prop:
                return self.interpolate_text(raw_prop, active_ctx)
            return copy.deepcopy(raw_prop)

        if expr == "$item":
            return copy.deepcopy(active_ctx.item)

        if expr.startswith("$item/"):
            sub = expr[len("$item/") :]
            if sub == "@name":
                if active_ctx.item_name is not None:
                    return active_ctx.item_name
                if isinstance(active_ctx.item, str):
                    return os.path.basename(active_ctx.item)
                return "" if default is None else default
            if sub == "@index":
                return active_ctx.item_index if active_ctx.item_index is not None else default
            if sub == "@path":
                return active_ctx.item if isinstance(active_ctx.item, str) else default
            if not isinstance(active_ctx.item, str):
                return copy.deepcopy(self._lookup_nested(active_ctx.item, sub, default))

        try:
            fs_path = self.resolve_fs_path(expr, active_ctx)
        except ValueError:
            return default
        return self.read_file_value(fs_path, default=default)

    def _lookup_nested(self, root: Any, dotted_or_slash: str, default: Any) -> Any:
        cur = root
        for part in [p for p in dotted_or_slash.split("/") if p]:
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            elif isinstance(cur, list) and part.isdigit():
                idx = int(part)
                if 0 <= idx < len(cur):
                    cur = cur[idx]
                else:
                    return default
            else:
                return default
        return cur

    def write_value(
        self,
        expr_path: str,
        value: Any,
        ctx: RenderContext | None = None,
        *,
        debounce_ms: int = 0,
    ) -> str:
        """Validate, normalize, cache, and persist a Civil typed value (in-place on existing files)."""
        active_ctx = ctx or self.default_context()
        abs_path = self.resolve_fs_path(expr_path, active_ctx)
        fname = os.path.basename(abs_path)
        tname = infer_type_from_filename(fname)
        raw = _encode_value_for_type(tname, value)
        if tname is not None:
            res = validate_and_normalize(tname, raw)
            canon_bytes = res.canonical_bytes
            norm_val = res.value
        else:
            canon_bytes = raw
            norm_val = value

        # Skip redundant writes when canonical bytes match current disk state
        existing_bytes = self._disk_bytes.get(abs_path)
        if existing_bytes is None and os.path.isfile(abs_path):
            try:
                with open(abs_path, "rb") as fh:
                    existing_bytes = fh.read()
                self._disk_bytes[abs_path] = existing_bytes
            except OSError:
                existing_bytes = None

        self._cache[abs_path] = copy.deepcopy(norm_val)
        if existing_bytes == canon_bytes and abs_path not in self._pending_writes:
            return abs_path

        if debounce_ms > 0:
            self._pending_writes[abs_path] = (canon_bytes, time.monotonic() + debounce_ms / 1000.0)
            return abs_path

        self._pending_writes.pop(abs_path, None)
        self._write_bytes_direct(abs_path, canon_bytes)
        return abs_path

    def _write_bytes_direct(self, abs_path: str, canon_bytes: bytes) -> None:
        if os.path.isfile(abs_path):
            try:
                with open(abs_path, "rb") as fh:
                    if fh.read() == canon_bytes:
                        self._disk_bytes[abs_path] = canon_bytes
                        return
            except OSError:
                pass
        else:
            parent = os.path.dirname(abs_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
        self._last_written[abs_path] = (canon_bytes, time.monotonic())
        with open(abs_path, "wb") as fh:
            fh.write(canon_bytes)
        self._disk_bytes[abs_path] = canon_bytes

    def flush_due_writes(self) -> int:
        now = time.monotonic()
        due = [p for p, (_b, deadline) in self._pending_writes.items() if deadline <= now]
        for abs_path in due:
            canon_bytes, _ = self._pending_writes.pop(abs_path)
            self._write_bytes_direct(abs_path, canon_bytes)
        return len(due)

    def flush_pending_writes(self) -> int:
        count = 0
        for abs_path, (canon_bytes, _deadline) in list(self._pending_writes.items()):
            self._pending_writes.pop(abs_path, None)
            self._write_bytes_direct(abs_path, canon_bytes)
            count += 1
        return count

    def has_pending_writes(self) -> bool:
        return bool(self._pending_writes)

    def next_pending_delay_ms(self) -> int | None:
        if not self._pending_writes:
            return None
        earliest = min(deadline for _b, deadline in self._pending_writes.values())
        return max(10, int((earliest - time.monotonic()) * 1000) + 5)

    def invalidate_path(self, path: str) -> None:
        abs_path = os.path.abspath(path)
        prefix = abs_path.rstrip("/") + "/"
        for key in list(self._cache.keys()):
            if key == abs_path or key.startswith(prefix):
                self._cache.pop(key, None)
        for key in list(self._disk_bytes.keys()):
            if key == abs_path or key.startswith(prefix):
                self._disk_bytes.pop(key, None)

    def is_self_write(self, path: str, window_sec: float = 1.0) -> bool:
        abs_path = os.path.abspath(path)
        entry = self._last_written.get(abs_path)
        if entry is None:
            return False
        written_bytes, ts = entry
        if time.monotonic() - ts > window_sec:
            self._last_written.pop(abs_path, None)
            return False
        if not os.path.isfile(abs_path):
            return False
        try:
            with open(abs_path, "rb") as fh:
                current = fh.read()
        except OSError:
            return False
        return current == written_bytes

    def list_items(self, expr_path: str, ctx: RenderContext | None = None) -> list[tuple[Any, str, int]]:
        """List sorted item subfolders inside a directory, or entries of a .list/.set file."""
        active_ctx = ctx or self.default_context()
        try:
            abs_path = self.resolve_fs_path(expr_path, active_ctx)
        except ValueError:
            return []
        if os.path.isdir(abs_path):
            try:
                names = sorted(
                    (
                        n
                        for n in os.listdir(abs_path)
                        if not n.startswith(".") and os.path.isdir(os.path.join(abs_path, n))
                    ),
                    key=_natural_sort_key,
                )
            except OSError:
                return []
            return [(os.path.join(abs_path, name), name, idx) for idx, name in enumerate(names)]
        if os.path.isfile(abs_path):
            val = self.read_file_value(abs_path, default=[])
            if isinstance(val, list):
                out: list[tuple[Any, str, int]] = []
                for idx, item in enumerate(val):
                    name = (
                        str(item.get("id") or item.get("name") or f"item_{idx}")
                        if isinstance(item, dict)
                        else f"item_{idx}"
                    )
                    out.append((item, name, idx))
                return out
        return []

    def interpolate_text(self, template: str, ctx: RenderContext | None = None) -> str:
        if not template or "{" not in template:
            return template
        active_ctx = ctx or self.default_context()

        def _replace(match: re.Match[str]) -> str:
            token = match.group(1).strip()
            if token.startswith(("$app/", "$session/", "$item", "$props/", "$var/")):
                return format_civil_text(self.read_ref(token, active_ctx, default=""))
            cand = os.path.join(self.app_dir, token)
            if os.path.isfile(cand):
                return format_civil_text(self.read_file_value(cand, default=""))
            return match.group(0)

        return _PLACEHOLDER_RE.sub(_replace, template)


class SessionManager:
    """Claims and releases isolated session folders using shared flock + PID tracking."""

    def __init__(self, app_dir: str) -> None:
        self.app_dir = os.path.abspath(os.path.expanduser(app_dir))
        self.sessions_root = os.path.join(self.app_dir, "Sessions")
        self.session_dir: str = self.app_dir
        self.session_id: str = "shared"
        self.mode: str = "shared"
        self._lock_fd: int | None = None

    def _read_pid(self, sdir: str) -> int:
        pid_file = os.path.join(sdir, "pid.u32")
        if not os.path.isfile(pid_file):
            return 0
        try:
            with open(pid_file, "rb") as fh:
                val = validate_and_normalize("u32", fh.read()).value
            return int(val)
        except (OSError, TypedValueError, ValueError):
            return 0

    def _write_pid(self, sdir: str, pid: int) -> None:
        os.makedirs(sdir, exist_ok=True)
        pid_file = os.path.join(sdir, "pid.u32")
        canon = validate_and_normalize("u32", f"{pid}\n".encode("utf-8")).canonical_bytes
        if os.path.isfile(pid_file):
            try:
                with open(pid_file, "rb") as fh:
                    if fh.read() == canon:
                        return
            except OSError:
                pass
        with open(pid_file, "wb") as fh:
            fh.write(canon)

    def _lock_path(self, sdir: str) -> str:
        os.makedirs(LOCK_ROOT, exist_ok=True)
        digest = hashlib.sha256(os.path.realpath(sdir).encode("utf-8")).hexdigest()[:24]
        return os.path.join(LOCK_ROOT, f"{digest}.lock")

    def _acquire_shared_lock(self, sdir: str) -> int:
        fd = os.open(self._lock_path(sdir), os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH)
            return fd
        except BaseException:
            os.close(fd)
            raise

    def _probe_no_shared_holders(self, sdir: str) -> bool:
        fd = os.open(self._lock_path(sdir), os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            return True
        except OSError:
            return False
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def _sorted_session_names(self) -> list[str]:
        if not os.path.isdir(self.sessions_root):
            return []
        names = [
            n
            for n in os.listdir(self.sessions_root)
            if not n.startswith(".") and os.path.isdir(os.path.join(self.sessions_root, n))
        ]

        def _sort_key(name: str) -> tuple[int, int | str]:
            m = _SESSION_NUM_RE.match(name)
            return (0, int(m.group(1))) if m else (1, name)

        return sorted(names, key=_sort_key)

    def _next_session_name(self) -> str:
        existing = set(self._sorted_session_names())
        idx = 0
        while f"session{idx}" in existing:
            idx += 1
        return f"session{idx}"

    def claim(
        self,
        *,
        session_mode: str,
        requested_session: str | None = None,
        new_session: bool = False,
    ) -> tuple[str, str]:
        self.release()
        self.mode = session_mode
        if session_mode != "isolated":
            self.session_dir = self.app_dir
            self.session_id = "shared"
            return self.session_id, self.session_dir

        os.makedirs(self.sessions_root, exist_ok=True)

        if requested_session:
            if "/" in requested_session or requested_session in (".", "..", ""):
                raise ValueError(f"Invalid session name: {requested_session!r}")
            cand_dir = os.path.join(self.sessions_root, requested_session)
            os.makedirs(cand_dir, exist_ok=True)
            self._lock_fd = self._acquire_shared_lock(cand_dir)
            if self._read_pid(cand_dir) != os.getpid():
                self._write_pid(cand_dir, os.getpid())
            self.session_id = requested_session
            self.session_dir = cand_dir
            return self.session_id, self.session_dir

        if not new_session:
            for sname in self._sorted_session_names():
                cand_dir = os.path.join(self.sessions_root, sname)
                busy, _ = self.is_session_locked_by_other(cand_dir)
                if busy:
                    continue
                self._lock_fd = self._acquire_shared_lock(cand_dir)
                self._write_pid(cand_dir, os.getpid())
                self.session_id = sname
                self.session_dir = cand_dir
                return self.session_id, self.session_dir

        sname = self._next_session_name()
        cand_dir = os.path.join(self.sessions_root, sname)
        os.makedirs(cand_dir, exist_ok=True)
        self._lock_fd = self._acquire_shared_lock(cand_dir)
        self._write_pid(cand_dir, os.getpid())
        self.session_id = sname
        self.session_dir = cand_dir
        return self.session_id, self.session_dir

    def is_session_locked_by_other(
        self, sdir: str, current_session_dir: str | None = None
    ) -> tuple[bool, int]:
        if current_session_dir and os.path.abspath(sdir) == os.path.abspath(current_session_dir):
            return False, os.getpid()
        if not self._probe_no_shared_holders(sdir):
            pid = self._read_pid(sdir)
            return True, (pid if pid > 0 else os.getpid())
        pid = self._read_pid(sdir)
        if pid > 0 and pid != os.getpid() and _is_pid_alive(pid):
            return True, pid
        return False, 0

    def release(self) -> None:
        if self.mode == "isolated" and self._lock_fd is not None:
            old_fd = self._lock_fd
            self._lock_fd = None
            try:
                fcntl.flock(old_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(old_fd)
            except OSError:
                pass
            try:
                probe_fd = os.open(self._lock_path(self.session_dir), os.O_CREAT | os.O_RDWR, 0o644)
                try:
                    fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    try:
                        if os.path.isdir(self.session_dir):
                            self._write_pid(self.session_dir, 0)
                    finally:
                        try:
                            fcntl.flock(probe_fd, fcntl.LOCK_UN)
                        except OSError:
                            pass
                except OSError:
                    pass
                finally:
                    try:
                        os.close(probe_fd)
                    except OSError:
                        pass
            except OSError:
                pass


def _has_canvas_in_tree(node: ChainNode | BlockNode) -> bool:
    if isinstance(node, BlockNode):
        return node.kind == "canvas"
    return any(_has_canvas_in_tree(child) for child in node.children)


def resolve_window_config(
    app_dir: str,
    session_dir: str | None = None,
    ui_root: ChainNode | BlockNode | None = None,
) -> WindowConfig:
    """Resolve layered Civil window metadata: session > sidecar .cws.dict > app scalars > defaults."""
    app_abs = os.path.abspath(os.path.expanduser(app_dir))
    state = StateTree(app_abs, session_dir)

    has_canvas = _has_canvas_in_tree(ui_root) if ui_root is not None else False
    base_name = os.path.basename(app_abs.rstrip("/"))
    title = (
        state.read_file_value(os.path.join(app_abs, "window.title.str"))
        or state.read_file_value(os.path.join(app_abs, "name.str"))
        or clean_app_stem(base_name)
    )
    width = state.read_file_value(os.path.join(app_abs, "window.width.u16"))
    height = state.read_file_value(os.path.join(app_abs, "window.height.u16"))
    resizable = state.read_file_value(os.path.join(app_abs, "window.resizable.bool"))
    mode_raw = state.read_file_value(os.path.join(app_abs, "session.mode.str"))

    # Layer 2: Folder sibling sidecar `<app_dir>.cws.dict`
    sidecar_path = app_abs.rstrip("/") + ".cws.dict"
    sidecar: Any = {}
    if os.path.isfile(sidecar_path):
        try:
            with open(sidecar_path, "rb") as fh:
                sidecar = _parse_civil_bytes(sidecar_path, fh.read())
        except (OSError, TypedValueError):
            sidecar = {}
    if isinstance(sidecar, dict):
        if isinstance(sidecar.get("launcher"), dict):
            l_cfg = sidecar["launcher"]
        else:
            l_cfg = sidecar
        if isinstance(l_cfg, dict):
            if l_cfg.get("title") is not None:
                title = str(l_cfg["title"])
            if l_cfg.get("width") is not None:
                width = int(l_cfg["width"])
            if l_cfg.get("height") is not None:
                height = int(l_cfg["height"])
            if l_cfg.get("resizable") is not None:
                resizable = bool(l_cfg["resizable"])
            if l_cfg.get("session_mode") is not None:
                mode_raw = str(l_cfg["session_mode"])

    # Layer 1: Per-session overrides
    if session_dir and os.path.abspath(session_dir) != app_abs:
        sess_abs = os.path.abspath(session_dir)
        s_title = state.read_file_value(os.path.join(sess_abs, "window.title.str"))
        s_w = state.read_file_value(os.path.join(sess_abs, "window.width.u16"))
        s_h = state.read_file_value(os.path.join(sess_abs, "window.height.u16"))
        s_r = state.read_file_value(os.path.join(sess_abs, "window.resizable.bool"))
        if s_title is not None:
            title = str(s_title)
        if s_w is not None:
            width = int(s_w)
        if s_h is not None:
            height = int(s_h)
        if s_r is not None:
            resizable = bool(s_r)

    if mode_raw is not None and str(mode_raw).strip():
        session_mode = "isolated" if str(mode_raw).strip().lower() == "isolated" else "shared"
    elif os.path.isdir(os.path.join(app_abs, "Sessions")):
        session_mode = "isolated"
    else:
        session_mode = "shared"

    return WindowConfig(
        title=str(title).strip() or os.path.basename(app_abs),
        width=int(width) if width is not None else (720 if has_canvas else 520),
        height=int(height) if height is not None else (640 if has_canvas else 600),
        resizable=True if resizable is None else bool(resizable),
        session_mode=session_mode,
    )


def summarize_session_state(app_dir: str, session_dir: str) -> str:
    """Build a concise human-readable progress summary from a session folder's Civil files."""
    if not os.path.isdir(session_dir):
        return "Fresh session"
    state = StateTree(app_dir, session_dir)
    parts: list[str] = []

    won = state.read_file_value(os.path.join(session_dir, "game_won.bool"))
    lvl_title = state.read_file_value(os.path.join(session_dir, "level_title.str"))
    lvl_file = state.read_file_value(os.path.join(session_dir, "level_file.str"))
    score = state.read_file_value(os.path.join(session_dir, "score.u32"))
    steps = state.read_file_value(os.path.join(session_dir, "steps.u32"))

    if won is True:
        parts.append("Completed")
    elif lvl_title:
        parts.append(str(lvl_title))
    elif lvl_file:
        parts.append(str(lvl_file))

    if score is not None:
        parts.append(f"Score: {score}")
    if steps is not None:
        parts.append(f"Steps: {steps}")

    if parts:
        return " · ".join(parts)

    fallback: list[str] = []
    for fname in sorted(os.listdir(session_dir)):
        if fname.startswith(".") or fname in ("pid.u32", "draw.list"):
            continue
        full = os.path.join(session_dir, fname)
        if not os.path.isfile(full):
            continue
        tname = infer_type_from_filename(fname)
        if tname is None or tname.startswith(("list", "dict", "set")) or tname in ("record", "bytes"):
            continue
        val = state.read_file_value(full)
        if val is None:
            continue
        stem = fname.rsplit(".", 1)[0]
        fallback.append(f"{stem}: {format_civil_text(val)}")
        if len(fallback) >= 3:
            break
    return " · ".join(fallback) if fallback else "Fresh session"


def inspect_app_sessions(
    app_dir: str,
    current_session_dir: str | None = None,
    *,
    workspaces_root: str | None = None,
) -> tuple[WindowConfig, list[SessionSummary]]:
    """Inspect a Civil folder's session mode and list all existing sessions with lock status."""
    raw_abs = os.path.abspath(os.path.expanduser(app_dir))
    if is_packed_cwapp(raw_abs):
        active_workdir = _peek_active_packed_workdir(raw_abs)
        if active_workdir is not None:
            return inspect_app_sessions(
                active_workdir,
                current_session_dir=current_session_dir,
                workspaces_root=workspaces_root,
            )
        stem = clean_app_stem(os.path.basename(raw_abs))
        with tempfile.TemporaryDirectory(prefix="civil-cwapp-inspect-") as tmp:
            extracted = os.path.join(tmp, stem)
            extract_cwapp_zip(raw_abs, extracted)
            return inspect_app_sessions(
                extracted,
                current_session_dir=current_session_dir,
                workspaces_root=workspaces_root,
            )
    app_abs = (
        resolve_cwapp_target(raw_abs, workspaces_root=workspaces_root)
        if os.path.isfile(raw_abs)
        else raw_abs
    )
    state = StateTree(app_abs)
    ui_root = load_ui_tree(app_abs, state)
    cfg = resolve_window_config(app_abs, ui_root=ui_root)
    if cfg.session_mode != "isolated":
        return cfg, []

    mgr = SessionManager(app_abs)
    summaries: list[SessionSummary] = []
    for sname in mgr._sorted_session_names():
        sdir = os.path.join(mgr.sessions_root, sname)
        is_cur = bool(
            current_session_dir and os.path.abspath(sdir) == os.path.abspath(current_session_dir)
        )
        busy, pid = mgr.is_session_locked_by_other(sdir, current_session_dir=current_session_dir)
        summaries.append(
            SessionSummary(
                session_id=sname,
                session_dir=sdir,
                subtitle=summarize_session_state(app_abs, sdir),
                active_pid=pid,
                in_use_by_other=busy,
                is_current=is_cur,
            )
        )
    return cfg, summaries


def resolve_launch_plan(
    target_path: str | None,
    *,
    requested_session: str | None = None,
    new_session: bool = False,
    workspaces_root: str | None = None,
) -> tuple[str | None, bool, WindowConfig | None, list[SessionSummary]]:
    """Determine launch target and whether a sessioned app requires showing the session picker."""
    if target_path is None:
        return None, False, None, []
    raw_abs = os.path.abspath(os.path.expanduser(target_path))
    launch_target = (
        raw_abs
        if is_packed_cwapp(raw_abs)
        else resolve_cwapp_target(raw_abs, workspaces_root=workspaces_root)
    )
    cfg, sessions = inspect_app_sessions(launch_target, workspaces_root=workspaces_root)
    needs_session_picker = (
        cfg.session_mode == "isolated" and requested_session is None and not new_session
    )
    return launch_target, needs_session_picker, cfg, sessions


def record_recent_launch(
    app_dir: str,
    title: str,
    session_mode: str,
    *,
    workspaces_root: str | None = None,
) -> bool:
    """Record or bump a launched folder inside `<workspace>/System/launcher_recents.list`."""
    from .manager import default_workspaces_root

    ws_root = os.path.abspath(os.path.expanduser(workspaces_root or default_workspaces_root()))
    app_abs = os.path.abspath(os.path.expanduser(app_dir))
    root_prefix = ws_root.rstrip("/") + "/"
    if not app_abs.startswith(root_prefix):
        return False

    rel = app_abs[len(root_prefix) :]
    parts = rel.split("/", 1)
    ws_name = parts[0]
    sub = parts[1] if len(parts) > 1 else ""
    if not ws_name or ws_name.startswith("."):
        return False
    if sub == "System" or sub.startswith("System/"):
        return False

    vpath = "/" + sub if sub else "/"
    ws_dir = os.path.join(ws_root, ws_name)
    sys_dir = os.path.join(ws_dir, "System")
    if not os.path.isdir(sys_dir):
        return False

    recents_file = os.path.join(ws_dir, LAUNCHER_RECENTS_REL)
    existing: list[dict[str, Any]] = []
    prev_count = 0
    if os.path.isfile(recents_file):
        try:
            with open(recents_file, "rb") as fh:
                parsed = validate_and_normalize("list", fh.read()).value
            if isinstance(parsed, list):
                for item in parsed:
                    if isinstance(item, dict):
                        if item.get("virtual_path") == vpath:
                            try:
                                prev_count = max(prev_count, int(item.get("launch_count", 0)))
                            except (TypeError, ValueError):
                                pass
                        else:
                            existing.append(item)
        except (OSError, TypedValueError):
            existing = []

    now_iso = dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    updated_entry = {
        "virtual_path": vpath,
        "title": str(title).strip() or os.path.basename(app_abs),
        "session_mode": str(session_mode),
        "last_launched_at": now_iso,
        "launch_count": prev_count + 1,
    }
    out_list = [updated_entry, *existing][:MAX_RECENT_LAUNCHES]
    canon = validate_and_normalize(
        "list", (json.dumps(out_list, indent=2, sort_keys=True) + "\n").encode("utf-8")
    ).canonical_bytes
    with open(recents_file, "wb") as fh:
        fh.write(canon)
    return True


def list_mounted_workspaces(
    workspaces_root: str | None = None,
    workspaces_provider: Callable[[], list[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """Return currently mounted Civil workspaces."""
    if workspaces_provider is not None:
        return [ws for ws in workspaces_provider() if bool(ws.get("mounted"))]

    from .cli import DaemonClient
    from .manager import default_workspaces_root

    ws_root_abs = os.path.abspath(os.path.expanduser(workspaces_root or default_workspaces_root()))
    def_abs = os.path.abspath(default_workspaces_root())
    use_default = ws_root_abs == def_abs
    client = DaemonClient(
        workspaces_root=None if use_default else ws_root_abs,
        prefer_dbus=use_default,
    )
    raw_ws = client.list_workspaces()
    return [
        ws
        for ws in raw_ws
        if bool(ws.get("mounted")) or (bool(ws.get("path")) and os.path.ismount(str(ws["path"])))
    ]


def list_recent_launches(
    workspaces_root: str | None = None,
    workspaces_provider: Callable[[], list[dict[str, Any]]] | None = None,
) -> tuple[list[str], list[RecentLaunchEntry]]:
    """Collect recently launched Civil folders across currently mounted workspaces only."""
    mounted = list_mounted_workspaces(
        workspaces_root=workspaces_root,
        workspaces_provider=workspaces_provider,
    )
    mounted_names = [str(ws["name"]) for ws in mounted if ws.get("name")]
    entries: list[RecentLaunchEntry] = []

    for ws in mounted:
        ws_name = str(ws.get("name") or "")
        ws_path = str(ws.get("path") or "")
        if not ws_name or not ws_path:
            continue
        recents_file = os.path.join(ws_path, LAUNCHER_RECENTS_REL)
        if not os.path.isfile(recents_file):
            continue
        try:
            with open(recents_file, "rb") as fh:
                parsed = validate_and_normalize("list", fh.read()).value
        except (OSError, TypedValueError):
            continue
        if not isinstance(parsed, list):
            continue

        for item in parsed:
            if not isinstance(item, dict):
                continue
            vpath = str(item.get("virtual_path") or "")
            if not vpath:
                continue
            host_path = ws_path if vpath == "/" else os.path.join(ws_path, vpath.lstrip("/"))
            if os.path.isdir(host_path):
                live_cfg = resolve_window_config(host_path)
            elif os.path.isfile(host_path) and host_path.endswith(CWAPP_SUFFIX):
                try:
                    live_cfg, _ = inspect_app_sessions(
                        host_path, workspaces_root=workspaces_root
                    )
                except Exception:
                    continue
            else:
                continue

            saved_title = str(item.get("title") or "").strip()
            title = live_cfg.title or saved_title or os.path.basename(host_path)
            entries.append(
                RecentLaunchEntry(
                    workspace=ws_name,
                    workspace_path=ws_path,
                    virtual_path=vpath,
                    host_path=host_path,
                    title=title,
                    session_mode=live_cfg.session_mode,
                    last_launched_at=str(item.get("last_launched_at") or ""),
                    launch_count=int(item.get("launch_count", 1) or 1),
                )
            )

    entries.sort(key=lambda e: e.last_launched_at, reverse=True)
    return mounted_names, entries


def _node_suffix_kind(name: str) -> str | None:
    if name.endswith(".chain") or name.endswith(".chain.dict"):
        return "chain"
    if name.endswith(".block") or name.endswith(".block.dict"):
        return "block"
    return None


def _read_folder_scalars(folder: str, state: StateTree) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Read exploded Civil property/style/prop files inside a .chain or .block directory."""
    props_fields: dict[str, Any] = {}
    style_fields: dict[str, Any] = {}
    comp_props: dict[str, Any] = {}

    for entry in sorted(os.listdir(folder)):
        if entry.startswith("."):
            continue
        full = os.path.join(folder, entry)
        if not os.path.isfile(full):
            continue
        if _node_suffix_kind(entry) is not None:
            continue
        tname = infer_type_from_filename(entry)
        if tname is None:
            continue
        val = state.read_file_value(full)
        if val is None and tname != "str":
            continue
        stem = entry.rsplit(".", 1)[0]
        if "." in stem and tname and "<" in tname:
            stem = stem.rsplit(".", 1)[0]

        if stem.startswith("prop."):
            prop_key = stem[len("prop.") :]
            comp_props[prop_key] = val
        elif stem == "props" and isinstance(val, dict):
            comp_props.update(val)
        elif stem in STYLE_FILE_STEMS:
            style_fields[stem] = val
        else:
            props_fields[stem] = val

    return props_fields, style_fields, comp_props


def _build_node_from_dict(node_id: str, data: dict[str, Any], default_kind: str = "chain") -> ChainNode | BlockNode:
    kind_marker = str(data.get("type") or default_kind).lower()
    raw_style: dict[str, Any] = {}
    if isinstance(data.get("style"), dict):
        raw_style.update(data["style"])
    for k in STYLE_FILE_STEMS:
        if k in data:
            raw_style[k] = data[k]

    props = dict(data.get("props") or {})
    if kind_marker == "block" or ("kind" in data and "children" not in data and data.get("type") != "chain"):
        raw_fields = {k: v for k, v in data.items() if k not in ("type", "style", "props") and k not in STYLE_FILE_STEMS}
        return BlockNode(
            node_id=node_id,
            kind=str(data.get("kind", "text")),
            text=str(data.get("text", "")),
            bind=data.get("bind"),
            placeholder=str(data.get("placeholder", "")),
            action=data.get("action"),
            action_args=dict(data.get("action_args") or {}),
            on_submit=data.get("on_submit"),
            logical_width=int(data.get("logical_width", 660)),
            logical_height=int(data.get("logical_height", 480)),
            min_value=float(data.get("min_value", 0.0)),
            max_value=float(data.get("max_value", 1_000_000.0)),
            step=float(data.get("step", 1.0)),
            visible_when=data.get("visible_when"),
            use=data.get("use"),
            props=props,
            style=StyleSpec.from_dict(raw_style),
            raw_style=raw_style,
            raw_fields=raw_fields,
        )

    children: list[ChainNode | BlockNode] = []
    for idx, child_raw in enumerate(data.get("children") or []):
        if isinstance(child_raw, dict):
            cid = str(child_raw.get("id") or f"{node_id}_{idx}")
            c_default = "block" if ("kind" in child_raw and "children" not in child_raw) else "chain"
            children.append(_build_node_from_dict(cid, child_raw, default_kind=c_default))

    raw_fields = {
        k: v
        for k, v in data.items()
        if k not in ("type", "style", "props", "children") and k not in STYLE_FILE_STEMS
    }
    return ChainNode(
        node_id=node_id,
        direction=str(data.get("direction", "vertical")),
        for_each=data.get("for_each"),
        empty_text=data.get("empty_text"),
        scroll=bool(data.get("scroll", False)),
        visible_when=data.get("visible_when"),
        use=data.get("use"),
        props=props,
        style=StyleSpec.from_dict(raw_style),
        raw_style=raw_style,
        raw_fields=raw_fields,
        children=children,
    )


def _load_ui_entry(entry_path: str, app_dir: str, state: StateTree, depth: int = 0) -> ChainNode | BlockNode:
    if depth > 16:
        raise ValueError(f"Component 'use.str' nesting exceeded max depth at {entry_path!r}")
    name = os.path.basename(entry_path)
    nkind = _node_suffix_kind(name) or "chain"
    node_id = os.path.relpath(entry_path, app_dir).replace("/", "__").replace(".", "_")

    if os.path.isfile(entry_path):
        data = state.read_file_value(entry_path, default={})
        if not isinstance(data, dict):
            data = {}
        node = _build_node_from_dict(node_id, data, default_kind=nkind)
    else:
        fields, raw_style, comp_props = _read_folder_scalars(entry_path, state)
        if nkind == "block":
            node = BlockNode(
                node_id=node_id,
                kind=str(fields.get("kind", "text")),
                text=str(fields.get("text", "")),
                bind=fields.get("bind"),
                placeholder=str(fields.get("placeholder", "")),
                action=fields.get("action"),
                action_args=dict(fields.get("action_args") or {}),
                on_submit=fields.get("on_submit"),
                logical_width=int(fields.get("logical_width", 660)),
                logical_height=int(fields.get("logical_height", 480)),
                min_value=float(fields.get("min_value", 0.0)),
                max_value=float(fields.get("max_value", 1_000_000.0)),
                step=float(fields.get("step", 1.0)),
                visible_when=fields.get("visible_when"),
                use=fields.get("use"),
                props=comp_props,
                style=StyleSpec.from_dict(raw_style),
                raw_style=raw_style,
                raw_fields=fields,
            )
        else:
            children: list[ChainNode | BlockNode] = []
            for child_name in sorted(os.listdir(entry_path)):
                if child_name.startswith("."):
                    continue
                if _node_suffix_kind(child_name) is None:
                    continue
                children.append(
                    _load_ui_entry(os.path.join(entry_path, child_name), app_dir, state, depth=depth + 1)
                )
            node = ChainNode(
                node_id=node_id,
                direction=str(fields.get("direction", "vertical")),
                for_each=fields.get("for_each"),
                empty_text=fields.get("empty_text"),
                scroll=bool(fields.get("scroll", False)),
                visible_when=fields.get("visible_when"),
                use=fields.get("use"),
                props=comp_props,
                style=StyleSpec.from_dict(raw_style),
                raw_style=raw_style,
                raw_fields=fields,
                children=children,
            )

    if node.use:
        rel = str(node.use).lstrip("/")
        if rel.startswith("$app/"):
            rel = rel[len("$app/") :]
        tmpl_path = state._confine_path(os.path.join(app_dir, rel))
        if os.path.exists(tmpl_path):
            template = _load_ui_entry(tmpl_path, app_dir, state, depth=depth + 1)
            node = _merge_template_node(template, node)
    if isinstance(node, ChainNode):
        node.children = [
            _resolve_node_uses(child, app_dir, state, depth + 1) for child in node.children
        ]
    return node


def _resolve_node_uses(
    node: ChainNode | BlockNode, app_dir: str, state: StateTree, depth: int
) -> ChainNode | BlockNode:
    if depth > 16:
        raise ValueError(f"Component 'use' nesting exceeded max depth at {node.node_id!r}")
    if node.use:
        rel = str(node.use).lstrip("/")
        if rel.startswith("$app/"):
            rel = rel[len("$app/") :]
        tmpl_path = state._confine_path(os.path.join(app_dir, rel))
        if os.path.exists(tmpl_path):
            template = _load_ui_entry(tmpl_path, app_dir, state, depth=depth + 1)
            node = _merge_template_node(template, node)
    if isinstance(node, ChainNode):
        node.children = [
            _resolve_node_uses(child, app_dir, state, depth + 1) for child in node.children
        ]
    return node


def _merge_template_node(
    template: ChainNode | BlockNode, override: ChainNode | BlockNode
) -> ChainNode | BlockNode:
    merged_style = dict(template.raw_style)
    merged_style.update(override.raw_style)
    merged_props = dict(template.props)
    merged_props.update(override.props)
    merged_fields = dict(template.raw_fields)
    merged_fields.update({k: v for k, v in override.raw_fields.items() if k != "use"})

    if isinstance(template, BlockNode):
        return BlockNode(
            node_id=override.node_id,
            kind=str(merged_fields.get("kind", template.kind)),
            text=str(merged_fields.get("text", template.text)),
            bind=merged_fields.get("bind", template.bind),
            placeholder=str(merged_fields.get("placeholder", template.placeholder)),
            action=merged_fields.get("action", template.action),
            action_args=dict(merged_fields.get("action_args", template.action_args) or {}),
            on_submit=merged_fields.get("on_submit", template.on_submit),
            logical_width=int(merged_fields.get("logical_width", template.logical_width)),
            logical_height=int(merged_fields.get("logical_height", template.logical_height)),
            min_value=float(merged_fields.get("min_value", template.min_value)),
            max_value=float(merged_fields.get("max_value", template.max_value)),
            step=float(merged_fields.get("step", template.step)),
            visible_when=merged_fields.get("visible_when", template.visible_when),
            use=None,
            props=merged_props,
            style=StyleSpec.from_dict(merged_style),
            raw_style=merged_style,
            raw_fields=merged_fields,
        )

    children = (
        override.children
        if isinstance(override, ChainNode) and override.children
        else copy.deepcopy(template.children)
    )
    return ChainNode(
        node_id=override.node_id,
        direction=str(merged_fields.get("direction", template.direction)),
        for_each=merged_fields.get("for_each", template.for_each),
        empty_text=merged_fields.get("empty_text", template.empty_text),
        scroll=bool(merged_fields.get("scroll", template.scroll)),
        visible_when=merged_fields.get("visible_when", template.visible_when),
        use=None,
        props=merged_props,
        style=StyleSpec.from_dict(merged_style),
        raw_style=merged_style,
        raw_fields=merged_fields,
        children=children,
    )


def _synthesize_auto_ui(app_dir: str) -> ChainNode:
    """Zero-config fallback UI rendering top-level typed Civil files inside any folder."""
    skip_dirs = {"System", "Sessions", "Levels", "Components", "Rules"}
    skip_files = {"rules.dict"}
    children: list[ChainNode | BlockNode] = [
        BlockNode(
            node_id="auto_header",
            kind="text",
            text=clean_app_stem(os.path.basename(app_dir.rstrip("/"))),
            style=StyleSpec(font_size=22, font_weight="bold"),
        )
    ]

    for entry in sorted(os.listdir(app_dir)):
        if entry.startswith(".") or entry in skip_files:
            continue
        full = os.path.join(app_dir, entry)
        if os.path.isdir(full):
            if entry in skip_dirs:
                continue
            children.append(
                BlockNode(
                    node_id=f"auto_dir_{entry}",
                    kind="text",
                    text=f"📁 {entry}",
                    style=StyleSpec(font_weight="bold", padding_y=4),
                )
            )
            continue
        tname = infer_type_from_filename(entry)
        if tname is None:
            continue
        base, _ = parse_type_spec(tname)
        bind_path = f"$app/{entry}"
        row_children: list[ChainNode | BlockNode] = [
            BlockNode(
                node_id=f"auto_lbl_{entry}",
                kind="text",
                text=entry,
                style=StyleSpec(expand=True, font_weight="bold"),
            )
        ]
        if base == "bool":
            row_children.append(BlockNode(node_id=f"auto_ctrl_{entry}", kind="checkbox", bind=bind_path))
        elif base in INT_BOUNDS or base in ("f32", "f64"):
            lo, hi = INT_BOUNDS.get(base, (-1_000_000, 1_000_000))
            row_children.append(
                BlockNode(
                    node_id=f"auto_ctrl_{entry}",
                    kind="number",
                    bind=bind_path,
                    min_value=float(max(lo, -1_000_000_000)),
                    max_value=float(min(hi, 1_000_000_000)),
                    step=1.0 if base in INT_BOUNDS else 0.1,
                )
            )
        elif base in ("str", "dec", "date", "time", "datetime", "duration", "uuid", "uri", "path"):
            row_children.append(
                BlockNode(
                    node_id=f"auto_ctrl_{entry}",
                    kind="input",
                    bind=bind_path,
                    style=StyleSpec(width=220),
                )
            )
        else:
            row_children.append(
                BlockNode(
                    node_id=f"auto_val_{entry}",
                    kind="text",
                    text=f"{{{bind_path}}}",
                )
            )
        children.append(
            ChainNode(
                node_id=f"auto_row_{entry}",
                direction="horizontal",
                style=StyleSpec(gap=10, padding=8, radius=8, border_width=1, border_color="#44444440"),
                children=row_children,
            )
        )

    return ChainNode(
        node_id="auto_root",
        direction="vertical",
        scroll=True,
        style=StyleSpec(gap=10, padding=16, expand=True),
        children=children,
    )


def load_ui_tree(app_dir: str, state: StateTree | None = None) -> ChainNode | BlockNode:
    """Discover and parse View.chain / UI.chain / view.chain.dict / view.dict or synthesize fallback UI."""
    app_abs = os.path.abspath(os.path.expanduser(app_dir))
    st = state or StateTree(app_abs)
    for cand in ("View.chain", "UI.chain", "view.chain.dict", "view.dict"):
        full = os.path.join(app_abs, cand)
        if os.path.exists(full):
            return _load_ui_entry(full, app_abs, st)
    return _synthesize_auto_ui(app_abs)


_CWAPP_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _resolve_cwapp_ref(ref_str: str, source_file: str, workspaces_root: str | None) -> str | None:
    from .manager import WorkspaceManager, default_workspaces_root

    ws_root = os.path.abspath(os.path.expanduser(workspaces_root or default_workspaces_root()))
    cur_ws: str | None = None
    prefix = ws_root.rstrip("/") + "/"
    if source_file.startswith(prefix):
        cur_ws = source_file[len(prefix) :].split("/", 1)[0]
    mgr = WorkspaceManager(workspaces_root=ws_root)
    resolved = mgr.resolve_ws_uri(ref_str, current_workspace=cur_ws)
    if resolved and resolved.get("host_path") and os.path.isdir(str(resolved["host_path"])):
        return os.path.abspath(str(resolved["host_path"]))
    return None


def write_folder_to_cwapp_zip(folder_dir: str, cwapp_file: str) -> dict[str, Any]:
    """Pack `folder_dir` contents into a binary-native ZIP `.cwapp` bundle atomically."""
    folder_abs = os.path.abspath(os.path.expanduser(folder_dir))
    if not os.path.isdir(folder_abs):
        raise FileNotFoundError(f"Civil app folder not found: {folder_abs}")

    cwapp_abs = os.path.abspath(os.path.expanduser(cwapp_file))
    parent_dir = os.path.dirname(cwapp_abs) or "."
    os.makedirs(parent_dir, exist_ok=True)
    # Match WorkspaceVFS atomic-save expectations whether creating new or replacing existing .cwapp
    if os.path.exists(cwapp_abs):
        tmp_path = os.path.join(parent_dir, f".civil-tmp.{os.getpid()}.{uuid.uuid4().hex[:10]}")
    else:
        tmp_path = os.path.join(
            parent_dir, f".civil-tmp.{os.getpid()}.{uuid.uuid4().hex[:10]}{CWAPP_SUFFIX}"
        )

    file_count = 0
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for cur_root, dirs, files in os.walk(folder_abs, topdown=True):
                dirs[:] = sorted(
                    d for d in dirs if d != "__pycache__" and not d.startswith(".civil-tmp.")
                )
                files_sorted = sorted(
                    f for f in files if not f.startswith(".civil-tmp.") and not f.endswith(".pyc")
                )
                rel_dir = os.path.relpath(cur_root, folder_abs)
                if rel_dir != "." and not dirs and not files_sorted:
                    rel_posix = rel_dir.replace(os.sep, "/").rstrip("/") + "/"
                    dinfo = zipfile.ZipInfo(rel_posix)
                    dinfo.external_attr = ((stat.S_IFDIR | 0o755) << 16) | 0x10
                    zf.writestr(dinfo, b"")

                for fname in files_sorted:
                    full_p = os.path.join(cur_root, fname)
                    try:
                        st = os.lstat(full_p)
                    except OSError:
                        continue
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    rel_file = (
                        fname if rel_dir == "." else os.path.join(rel_dir, fname)
                    ).replace(os.sep, "/")
                    if rel_file.startswith("Sessions/") and rel_file.endswith("/pid.u32"):
                        payload = b"0\n"
                    else:
                        with open(full_p, "rb") as src_fh:
                            payload = src_fh.read()
                    lt = time.localtime(max(st.st_mtime, 315532800))[:6]
                    zinfo = zipfile.ZipInfo(rel_file, date_time=lt)
                    zinfo.compress_type = zipfile.ZIP_DEFLATED
                    zinfo.external_attr = (stat.S_IMODE(st.st_mode) | stat.S_IFREG) << 16
                    zf.writestr(zinfo, payload)
                    file_count += 1
        os.replace(tmp_path, cwapp_abs)
    except BaseException:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return {
        "cwapp_path": cwapp_abs,
        "size_bytes": os.path.getsize(cwapp_abs),
        "file_count": file_count,
    }


def extract_cwapp_zip(cwapp_file: str, dest_dir: str) -> str:
    """Safely extract a packed `.cwapp` ZIP archive into `dest_dir`."""
    cwapp_abs = os.path.abspath(os.path.expanduser(cwapp_file))
    dest_abs = os.path.abspath(os.path.expanduser(dest_dir))
    if not zipfile.is_zipfile(cwapp_abs):
        raise ValueError(f"Not a packed .cwapp ZIP archive: {cwapp_abs}")

    os.makedirs(dest_abs, exist_ok=True)
    with zipfile.ZipFile(cwapp_abs, "r") as zf:
        members = zf.infolist()
        for info in members:
            norm = info.filename.replace("\\", "/")
            while norm.startswith("./"):
                norm = norm[2:]
            if not norm:
                continue
            if info.filename.startswith(("/", "\\")) or ".." in norm.split("/"):
                raise ValueError(f"Unsafe archive entry path in {cwapp_abs}: {info.filename!r}")
            target_path = os.path.abspath(os.path.join(dest_abs, *norm.rstrip("/").split("/")))
            if target_path != dest_abs and not target_path.startswith(dest_abs + os.sep):
                raise ValueError(f"Archive entry escapes destination: {info.filename!r}")
            if info.is_dir() or norm.endswith("/"):
                os.makedirs(target_path, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target_path), exist_ok=True)
            with zf.open(info, "r") as src_fh, open(target_path, "wb") as dst_fh:
                shutil.copyfileobj(src_fh, dst_fh)
            mode = (info.external_attr >> 16) & 0o777
            if mode:
                try:
                    os.chmod(target_path, mode)
                except OSError:
                    pass

    entries = [e for e in os.listdir(dest_abs) if not e.startswith(".civil-tmp.")]
    if (
        len(entries) == 1
        and os.path.isdir(os.path.join(dest_abs, entries[0]))
        and not is_runnable_civil_folder(dest_abs)
    ):
        inner = os.path.join(dest_abs, entries[0])
        for child in os.listdir(inner):
            shutil.move(os.path.join(inner, child), os.path.join(dest_abs, child))
        os.rmdir(inner)
    return dest_abs


def resolve_cwapp_target(path: str, workspaces_root: str | None = None) -> str:
    """Resolve a Civil folder or unpacked `.cwapp` launcher stub to its target app directory."""
    raw_abs = os.path.abspath(os.path.expanduser(path))
    if os.path.isdir(raw_abs):
        return raw_abs

    if is_packed_cwapp(raw_abs):
        raise ValueError(
            "Packed .cwapp ZIP must be extracted before resolving as a directory; use prepare_launch_target"
        )

    if os.path.isfile(raw_abs) and raw_abs.endswith(CWAPP_SUFFIX):
        data: dict[str, Any] = {}
        try:
            with open(raw_abs, "r", encoding="utf-8") as fh:
                stripped = fh.read().strip()
        except OSError as exc:
            raise FileNotFoundError(f"Could not read {raw_abs}: {exc}") from exc

        if stripped:
            if stripped.startswith("{"):
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"Invalid JSON in {raw_abs}: {exc}") from exc
                if not isinstance(parsed, dict):
                    raise ValueError(f"{raw_abs} JSON payload must be an object")
                data = parsed
            else:
                data = {"folder": stripped}

        parent = os.path.dirname(raw_abs)
        stem = os.path.basename(raw_abs)[: -len(CWAPP_SUFFIX)]
        explicit = data.get("folder") or data.get("target") or data.get("path")
        if isinstance(explicit, str) and explicit.strip():
            t = explicit.strip()
            if t.startswith("ws://") or _CWAPP_UUID_RE.match(t):
                resolved = _resolve_cwapp_ref(t, raw_abs, workspaces_root)
                if resolved is not None:
                    return resolved
                raise FileNotFoundError(
                    f"Civil app target {t!r} referenced by {raw_abs} could not be resolved"
                )
            if t.startswith("/") and not os.path.isdir(t):
                from .manager import default_workspaces_root

                ws_root = os.path.abspath(
                    os.path.expanduser(workspaces_root or default_workspaces_root())
                )
                prefix = ws_root.rstrip("/") + "/"
                if raw_abs.startswith(prefix):
                    ws_name = raw_abs[len(prefix) :].split("/", 1)[0]
                    ws_cand = os.path.abspath(os.path.join(ws_root, ws_name, t.lstrip("/")))
                    if os.path.isdir(ws_cand):
                        return ws_cand
            cand = os.path.abspath(os.path.join(parent, os.path.expanduser(t)))
            if os.path.isdir(cand):
                return cand
            raise FileNotFoundError(f"Civil app folder {t!r} referenced by {raw_abs} not found")

        visible_sibling = os.path.join(parent, stem)
        if os.path.isdir(visible_sibling):
            return visible_sibling
        if is_runnable_civil_folder(parent):
            return parent
        raise FileNotFoundError(
            f"No companion Civil app folder ({stem}/) found for {raw_abs}"
        )

    raise FileNotFoundError(f"Civil app folder or .cwapp not found: {raw_abs}")


def _packed_runtime_paths(cwapp_path: str) -> tuple[str, str, str, str]:
    base = os.path.join(tempfile.gettempdir(), f"civil-cwapp-runtime-{os.getuid()}")
    os.makedirs(base, mode=0o700, exist_ok=True)
    canon = os.path.realpath(os.path.abspath(os.path.expanduser(cwapp_path)))
    digest = hashlib.sha256(canon.encode("utf-8")).hexdigest()[:24]
    stem = clean_app_stem(os.path.basename(canon))
    runtime_root = os.path.join(base, digest)
    work_dir = os.path.join(runtime_root, stem)
    coord_lock = os.path.join(base, f"{digest}.coord.lock")
    inst_lock = os.path.join(base, f"{digest}.inst.lock")
    return runtime_root, work_dir, coord_lock, inst_lock


def _peek_active_packed_workdir(cwapp_path: str) -> str | None:
    _, work_dir, _, inst_lock = _packed_runtime_paths(cwapp_path)
    if not os.path.isfile(inst_lock) or not os.path.isdir(work_dir):
        return None
    probe_fd = os.open(inst_lock, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            fcntl.flock(probe_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        return None
    except OSError:
        return work_dir
    finally:
        try:
            os.close(probe_fd)
        except OSError:
            pass


def acquire_packed_cwapp_runtime(cwapp_path: str) -> tuple[str, str, int]:
    """Acquire a shared reference-counted runtime extraction directory for a packed `.cwapp`."""
    runtime_root, work_dir, coord_lock, inst_lock = _packed_runtime_paths(cwapp_path)
    coord_fd = os.open(coord_lock, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(coord_fd, fcntl.LOCK_EX)
    try:
        probe_fd = os.open(inst_lock, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            has_active = False
            try:
                fcntl.flock(probe_fd, fcntl.LOCK_UN)
            except OSError:
                pass
        except OSError:
            has_active = True
        finally:
            try:
                os.close(probe_fd)
            except OSError:
                pass

        if not has_active or not os.path.isdir(work_dir):
            shutil.rmtree(runtime_root, ignore_errors=True)
            extract_cwapp_zip(cwapp_path, work_dir)

        inst_fd = os.open(inst_lock, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(inst_fd, fcntl.LOCK_SH)
        except BaseException:
            os.close(inst_fd)
            raise
        return work_dir, runtime_root, inst_fd
    finally:
        try:
            fcntl.flock(coord_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(coord_fd)
        except OSError:
            pass


def sync_packed_cwapp_runtime(work_dir: str, cwapp_path: str) -> None:
    """Safely serialize syncing a shared packed runtime folder back into its `.cwapp` ZIP."""
    _, _, coord_lock, _ = _packed_runtime_paths(cwapp_path)
    coord_fd = os.open(coord_lock, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(coord_fd, fcntl.LOCK_EX)
    try:
        if os.path.isdir(work_dir) and (
            not os.path.exists(cwapp_path) or is_packed_cwapp(cwapp_path)
        ):
            write_folder_to_cwapp_zip(work_dir, cwapp_path)
    finally:
        try:
            fcntl.flock(coord_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(coord_fd)
        except OSError:
            pass


def release_packed_cwapp_runtime(
    cwapp_path: str, inst_fd: int | None, *, sync_back: bool = True
) -> None:
    """Release an instance lease on a packed `.cwapp` runtime dir, cleaning up when last exits."""
    runtime_root, work_dir, coord_lock, inst_lock = _packed_runtime_paths(cwapp_path)
    coord_fd = os.open(coord_lock, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(coord_fd, fcntl.LOCK_EX)
    try:
        if sync_back and os.path.isdir(work_dir) and (
            not os.path.exists(cwapp_path) or is_packed_cwapp(cwapp_path)
        ):
            try:
                write_folder_to_cwapp_zip(work_dir, cwapp_path)
            except OSError:
                pass
        if inst_fd is not None:
            try:
                fcntl.flock(inst_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(inst_fd)
            except OSError:
                pass
        probe_fd = os.open(inst_lock, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                fcntl.flock(probe_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            shutil.rmtree(runtime_root, ignore_errors=True)
        except OSError:
            pass
        finally:
            try:
                os.close(probe_fd)
            except OSError:
                pass
    finally:
        try:
            fcntl.flock(coord_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(coord_fd)
        except OSError:
            pass


def prepare_launch_target(
    path: str, workspaces_root: str | None = None
) -> tuple[str, str, str | None]:
    """Return `(working_app_dir, launch_source_path, temp_cleanup_root)` for a folder or `.cwapp`."""
    raw_abs = os.path.abspath(os.path.expanduser(path))
    if is_packed_cwapp(raw_abs):
        stem = clean_app_stem(os.path.basename(raw_abs))
        temp_root = tempfile.mkdtemp(prefix=f"civil-cwapp-{stem}-")
        work_dir = os.path.join(temp_root, stem)
        try:
            extract_cwapp_zip(raw_abs, work_dir)
        except BaseException:
            shutil.rmtree(temp_root, ignore_errors=True)
            raise
        return work_dir, raw_abs, temp_root

    folder_abs = resolve_cwapp_target(raw_abs, workspaces_root=workspaces_root)
    return folder_abs, folder_abs, None


def summarize_folder_for_pack(
    target_path: str, workspaces_root: str | None = None
) -> dict[str, Any]:
    """Inspect a Civil folder or `.cwapp` stub before packing into a binary ZIP `.cwapp`."""
    raw_abs = os.path.abspath(os.path.expanduser(target_path))
    if os.path.isdir(raw_abs):
        folder_abs = raw_abs
        parent = os.path.dirname(folder_abs.rstrip("/"))
        stem = clean_app_stem(os.path.basename(folder_abs.rstrip("/")))
        cwapp_file = os.path.join(parent, f"{stem}{CWAPP_SUFFIX}")
    elif raw_abs.endswith(CWAPP_SUFFIX) and os.path.isfile(raw_abs):
        cwapp_file = raw_abs
        if is_packed_cwapp(cwapp_file):
            parent = os.path.dirname(cwapp_file)
            stem = os.path.basename(cwapp_file)[: -len(CWAPP_SUFFIX)]
            sibling = os.path.join(parent, stem)
            if os.path.isdir(sibling):
                folder_abs = sibling
            else:
                raise FileNotFoundError(
                    f"No external folder found beside packed {cwapp_file}; unpack first to re-pack"
                )
        else:
            folder_abs = resolve_cwapp_target(cwapp_file, workspaces_root=workspaces_root)
    else:
        raise FileNotFoundError(f"Civil app folder or .cwapp not found: {raw_abs}")

    file_count = 0
    total_bytes = 0
    for cur_root, dirs, files in os.walk(folder_abs, topdown=True):
        dirs[:] = [d for d in dirs if d != "__pycache__" and not d.startswith(".civil-tmp.")]
        for fname in files:
            if fname.startswith(".civil-tmp.") or fname.endswith(".pyc"):
                continue
            full_p = os.path.join(cur_root, fname)
            try:
                st = os.lstat(full_p)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                file_count += 1
                total_bytes += st.st_size

    return {
        "folder_path": folder_abs,
        "folder_name": os.path.basename(folder_abs.rstrip("/")),
        "cwapp_path": cwapp_file,
        "file_count": file_count,
        "total_bytes": total_bytes,
        "cwapp_exists": os.path.isfile(cwapp_file),
        "cwapp_already_packed": is_packed_cwapp(cwapp_file),
    }


def pack_folder_as_cwapp(
    target_path: str,
    *,
    delete_folder: bool = False,
    unpacked_stub: bool = False,
    workspaces_root: str | None = None,
) -> dict[str, Any]:
    """Pack a Civil app folder into `<Name>.cwapp` (ZIP by default, or 3-byte stub with unpacked_stub)."""
    info = summarize_folder_for_pack(target_path, workspaces_root=workspaces_root)
    folder_abs = str(info["folder_path"])
    cwapp_file = str(info["cwapp_path"])
    if os.path.exists(cwapp_file) and not os.path.isfile(cwapp_file):
        raise FileExistsError(f"Target .cwapp path exists and is not a file: {cwapp_file}")

    if unpacked_stub:
        with open(cwapp_file, "wb") as fh:
            fh.write(b"{}\n")
        return {
            "cwapp_path": cwapp_file,
            "folder_path": folder_abs,
            "packed": False,
            "size_bytes": 3,
            "deleted_folder": False,
        }

    zinfo = write_folder_to_cwapp_zip(folder_abs, cwapp_file)
    if delete_folder:
        shutil.rmtree(folder_abs)
    return {
        "cwapp_path": cwapp_file,
        "folder_path": folder_abs,
        "packed": True,
        "size_bytes": zinfo["size_bytes"],
        "file_count": zinfo["file_count"],
        "deleted_folder": bool(delete_folder),
    }


def unpack_cwapp_to_folder(
    cwapp_path: str, *, overwrite: bool = False, workspaces_root: str | None = None
) -> dict[str, Any]:
    """Extract a packed `.cwapp` ZIP into `<Name>/` beside `<Name>.cwapp` and reset stub to `{}\\n`."""
    cwapp_abs = os.path.abspath(os.path.expanduser(cwapp_path))
    if not (os.path.isfile(cwapp_abs) and cwapp_abs.endswith(CWAPP_SUFFIX)):
        raise FileNotFoundError(f"Not a .cwapp file: {cwapp_abs}")

    if not is_packed_cwapp(cwapp_abs):
        folder_abs = resolve_cwapp_target(cwapp_abs, workspaces_root=workspaces_root)
        return {
            "folder_path": folder_abs,
            "cwapp_path": cwapp_abs,
            "already_unpacked": True,
        }

    parent = os.path.dirname(cwapp_abs)
    stem = os.path.basename(cwapp_abs)[: -len(CWAPP_SUFFIX)]
    dest_dir = os.path.join(parent, stem)
    if os.path.exists(dest_dir) and not overwrite:
        raise FileExistsError(f"Destination folder already exists: {dest_dir}")

    stage_dir = os.path.join(parent, f".civil-tmp.unpack.{os.getpid()}.{uuid.uuid4().hex[:10]}")
    try:
        extract_cwapp_zip(cwapp_abs, stage_dir)
        if os.path.exists(dest_dir):
            shutil.rmtree(dest_dir)
        os.rename(stage_dir, dest_dir)
    except BaseException:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise

    with open(cwapp_abs, "wb") as fh:
        fh.write(b"{}\n")
    return {
        "folder_path": dest_dir,
        "cwapp_path": cwapp_abs,
        "already_unpacked": False,
    }
