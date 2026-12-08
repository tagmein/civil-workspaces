"""Authoritative Civil Workspaces type system: validation, canonicalization, and conversion.

Used both for user-created typed files (e.g. four.i32, samples.i32.list) and for
Civil's own in-workspace metadata files (System/objects.dict, System/workspace.record,
System/relationships.list, System/next_ino.u64, etc.).
"""

from __future__ import annotations

import datetime as dt
import decimal
import errno
import io
import json
import math
import re
import struct
import urllib.parse
import uuid
import zipfile
from dataclasses import dataclass
from typing import Any


class TypedValueError(ValueError):
    """Base error for invalid typed values."""

    errno_code: int = errno.EINVAL


class TypedSyntaxError(TypedValueError):
    """Value cannot be parsed as the authoritative type."""

    errno_code: int = errno.EINVAL


class TypedRangeError(TypedValueError):
    """Numeric value is outside the authoritative type's valid bounds."""

    errno_code: int = errno.ERANGE


class TypedConversionError(TypedValueError):
    """Explicit conversion between types failed."""

    errno_code: int = errno.EINVAL


INT_BOUNDS: dict[str, tuple[int, int]] = {
    "i8": (-(1 << 7), (1 << 7) - 1),
    "i16": (-(1 << 15), (1 << 15) - 1),
    "i32": (-(1 << 31), (1 << 31) - 1),
    "i64": (-(1 << 63), (1 << 63) - 1),
    "i128": (-(1 << 127), (1 << 127) - 1),
    "u8": (0, (1 << 8) - 1),
    "u16": (0, (1 << 16) - 1),
    "u32": (0, (1 << 32) - 1),
    "u64": (0, (1 << 64) - 1),
    "u128": (0, (1 << 128) - 1),
}

SCALAR_TYPES: frozenset[str] = frozenset(
    {
        "bool",
        *INT_BOUNDS.keys(),
        "f32",
        "f64",
        "dec",
        "str",
        "bytes",
        "date",
        "time",
        "datetime",
        "duration",
        "uuid",
        "uri",
        "path",
    }
)

COMPOSITE_TYPES: frozenset[str] = frozenset({"list", "dict", "set", "record", "ref", "cwapp"})
PARAMETERIZED_CONTAINERS: frozenset[str] = frozenset({"list", "dict", "set"})
ALL_BASE_TYPES: frozenset[str] = SCALAR_TYPES | COMPOSITE_TYPES | frozenset({"file"})

SIDECAR_SUFFIX = ".cws.dict"
STREAMING_TYPES: frozenset[str] = frozenset({"file", "bytes"})

BOOL_TRUE_STRINGS: frozenset[str] = frozenset({"1", "true", "t", "yes", "y", "on"})
BOOL_FALSE_STRINGS: frozenset[str] = frozenset({"0", "false", "f", "no", "n", "off"})
BOOL_ALL_STRINGS: frozenset[str] = BOOL_TRUE_STRINGS | BOOL_FALSE_STRINGS


def parse_bool_text(text: str) -> bool:
    """Parse flexible human/numeric boolean text into a canonical Python bool."""
    low = text.strip().lower()
    if low in BOOL_TRUE_STRINGS:
        return True
    if low in BOOL_FALSE_STRINGS:
        return False
    raise TypedSyntaxError(
        f"Invalid .bool value: {text.strip()!r} (expected 0/1, true/false, yes/no, or on/off)"
    )

_INT_RE = re.compile(r"^[+-]?[0-9]+$")
_INT_PREFIX_RE = re.compile(r"^\s*[+-]?[0-9]*$")
_ISO_DURATION_RE = re.compile(
    r"^[+-]?P"
    r"(?:(?P<years>\d+(?:\.\d+)?)Y)?"
    r"(?:(?P<months>\d+(?:\.\d+)?)M)?"
    r"(?:(?P<weeks>\d+(?:\.\d+)?)W)?"
    r"(?:(?P<days>\d+(?:\.\d+)?)D)?"
    r"(?:T"
    r"(?:(?P<hours>\d+(?:\.\d+)?)H)?"
    r"(?:(?P<minutes>\d+(?:\.\d+)?)M)?"
    r"(?:(?P<seconds>\d+(?:\.\d+)?)S)?"
    r")?$"
)
_URI_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*$")
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_WS_REF_RE = re.compile(r"^ws://([^/]+)/([^/\s]+)$")


@dataclass(frozen=True)
class ValidationResult:
    type_name: str
    value: Any
    canonical_bytes: bytes


def parse_type_spec(type_name: str) -> tuple[str, str | None]:
    """Parse canonical type strings like 'i32', 'list', 'list<i32>', 'dict<f64>'."""
    t = type_name.strip()
    if "<" in t and t.endswith(">"):
        base, inner = t.split("<", 1)
        inner = inner[:-1].strip()
        if base not in PARAMETERIZED_CONTAINERS:
            raise TypedSyntaxError(f"Type '{base}' cannot be parameterized")
        if not inner:
            raise TypedSyntaxError(f"Empty element type in '{type_name}'")
        # Validate inner recursively
        parse_type_spec(inner)
        return base, inner
    if t not in ALL_BASE_TYPES:
        raise TypedSyntaxError(f"Unknown Civil type '{type_name}'")
    return t, None


def is_valid_type_name(type_name: str) -> bool:
    try:
        parse_type_spec(type_name)
        return True
    except TypedValueError:
        return False


def infer_type_from_filename(filename: str) -> str | None:
    """Infer an explicit Civil type from filename suffixes.

    Returns None for ordinary OS filenames (which become Civil type 'file').

    Examples:
        four.i32         -> 'i32'
        samples.i32.list -> 'list<i32>'
        tags.str.set     -> 'set<str>'
        scores.f64.dict  -> 'dict<f64>'
        foo.txt.cws.dict -> 'dict'
        hello.sh         -> None  (handled as Civil type 'file')
    """
    if not filename or filename.startswith(".") and "." not in filename[1:]:
        return None
    parts = filename.split(".")
    if len(parts) < 2:
        return None
    last = parts[-1]
    if last == "file" or last not in ALL_BASE_TYPES:
        return None
    if last in PARAMETERIZED_CONTAINERS and len(parts) >= 3:
        prev = parts[-2]
        if prev != "file" and prev in ALL_BASE_TYPES:
            return f"{last}<{prev}>"
    return last


def is_sidecar_filename(filename: str) -> bool:
    return filename.endswith(SIDECAR_SUFFIX) and len(filename) > len(SIDECAR_SUFFIX)


def sidecar_path_for(vpath: str) -> str:
    return f"{vpath}{SIDECAR_SUFFIX}"


def sidecar_target_for(vpath: str) -> str | None:
    if vpath.endswith(SIDECAR_SUFFIX) and len(vpath) > len(SIDECAR_SUFFIX):
        return vpath[: -len(SIDECAR_SUFFIX)]
    return None


def is_streaming_type(type_name: str | None) -> bool:
    return type_name is None or type_name in STREAMING_TYPES


def detect_mime_type(filename: str, sample: bytes = b"") -> str:
    """Guess a MIME type for an OS 'file' object using GLib/Gio content sniffing."""
    try:
        from gi.repository import Gio

        ctype, _uncertain = Gio.content_type_guess(filename, sample or None)
        if ctype:
            mime = Gio.content_type_get_mime_type(ctype)
            if mime:
                return mime
    except Exception:
        pass
    import mimetypes

    guessed, _ = mimetypes.guess_type(filename)
    return guessed or "application/octet-stream"


def suffix_for_type(type_name: str) -> str:
    """Return canonical filename suffix for a Civil type."""
    base, inner = parse_type_spec(type_name)
    if inner is not None:
        inner_base, _ = parse_type_spec(inner)
        return f".{inner_base}.{base}"
    return f".{base}"


def replace_type_suffix(filename: str, old_type: str | None, new_type: str) -> str:
    """Replace an existing typed suffix with the target type's suffix."""
    new_suffix = suffix_for_type(new_type)
    if old_type:
        old_suffix = suffix_for_type(old_type)
        if filename.endswith(old_suffix):
            return filename[: -len(old_suffix)] + new_suffix
    inferred = infer_type_from_filename(filename)
    if inferred:
        inf_suffix = suffix_for_type(inferred)
        if filename.endswith(inf_suffix):
            return filename[: -len(inf_suffix)] + new_suffix
    return filename + new_suffix


def rename_conflicts_with_authoritative_type(
    authoritative_type: str | None, new_filename: str
) -> bool:
    """Return True if renaming to new_filename implies a conflicting Civil type."""
    if authoritative_type is None:
        return False
    inferred_new = infer_type_from_filename(new_filename)
    if inferred_new is None:
        # Renaming four.i32 -> four (no typed suffix) keeps authoritative i32
        return False
    return inferred_new != authoritative_type


def default_bytes_for_type(type_name: str) -> bytes:
    """Return a valid canonical initial payload for an empty newly-created typed file."""
    base, _ = parse_type_spec(type_name)
    if base == "bool":
        return b"0"
    if base in INT_BOUNDS:
        return b"0\n"
    if base in ("f32", "f64"):
        return b"0.0\n"
    if base == "dec":
        return b"0\n"
    if base == "str":
        return b""
    if base == "bytes":
        return b""
    if base == "date":
        return (dt.date.today().isoformat() + "\n").encode("utf-8")
    if base == "time":
        return b"00:00:00\n"
    if base == "datetime":
        return (
            dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
            + "\n"
        ).encode("utf-8")
    if base == "duration":
        return b"PT0S\n"
    if base == "uuid":
        return (str(uuid.uuid4()) + "\n").encode("utf-8")
    if base == "uri":
        return b"about:blank\n"
    if base == "path":
        return b"/\n"
    if base in ("list", "set"):
        return b"[]\n"
    if base in ("dict", "record", "cwapp"):
        return b"{}\n"
    if base == "ref":
        return (str(uuid.UUID(int=0)) + "\n").encode("utf-8")
    return b""


def _validate_scalar_text(base: str, text: str) -> tuple[Any, str]:
    stripped = text.strip()

    if base == "bool":
        val = parse_bool_text(stripped)
        return val, ("1" if val else "0")

    if base in INT_BOUNDS:
        if not _INT_RE.match(stripped):
            raise TypedSyntaxError(f"Invalid .{base} integer: {stripped!r}")
        val = int(stripped, 10)
        lo, hi = INT_BOUNDS[base]
        if val < lo or val > hi:
            raise TypedRangeError(f"Value {val} out of range for .{base} [{lo}, {hi}]")
        return val, str(val)

    if base == "f32":
        if not stripped:
            raise TypedSyntaxError("Empty .f32 value")
        try:
            val = float(stripped)
        except ValueError as exc:
            raise TypedSyntaxError(f"Invalid .f32 value: {stripped!r}") from exc
        if not math.isfinite(val):
            raise TypedRangeError(f"Non-finite .f32 value not allowed: {stripped!r}")
        try:
            packed = struct.pack(">f", val)
            unpacked = struct.unpack(">f", packed)[0]
        except OverflowError as exc:
            raise TypedRangeError(f"Value {val} overflows .f32") from exc
        if not math.isfinite(unpacked):
            raise TypedRangeError(f"Value {val} overflows .f32")
        return unpacked, repr(unpacked)

    if base == "f64":
        if not stripped:
            raise TypedSyntaxError("Empty .f64 value")
        try:
            val = float(stripped)
        except ValueError as exc:
            raise TypedSyntaxError(f"Invalid .f64 value: {stripped!r}") from exc
        if not math.isfinite(val):
            raise TypedRangeError(f"Non-finite .f64 value not allowed: {stripped!r}")
        try:
            struct.pack(">d", val)
        except OverflowError as exc:
            raise TypedRangeError(f"Value {val} overflows .f64") from exc
        return val, repr(val)

    if base == "dec":
        if not stripped:
            raise TypedSyntaxError("Empty .dec value")
        try:
            d = decimal.Decimal(stripped)
        except decimal.InvalidOperation as exc:
            raise TypedSyntaxError(f"Invalid .dec decimal: {stripped!r}") from exc
        if not d.is_finite():
            raise TypedRangeError(f"Non-finite .dec value not allowed: {stripped!r}")
        return d, format(d, "f") if "E" not in str(d) and "e" not in str(d) else str(d)

    if base == "date":
        if len(stripped) != 10:
            raise TypedSyntaxError(f"Invalid .date (expected YYYY-MM-DD): {stripped!r}")
        try:
            val = dt.date.fromisoformat(stripped)
        except ValueError as exc:
            raise TypedSyntaxError(f"Invalid .date: {stripped!r}") from exc
        return val, val.isoformat()

    if base == "time":
        if not stripped or "T" in stripped:
            raise TypedSyntaxError(f"Invalid .time: {stripped!r}")
        norm_in = stripped[:-1] + "+00:00" if stripped.endswith("Z") else stripped
        try:
            val = dt.time.fromisoformat(norm_in)
        except ValueError as exc:
            raise TypedSyntaxError(f"Invalid .time: {stripped!r}") from exc
        out = val.isoformat()
        if out.endswith("+00:00"):
            out = out[:-6] + "Z"
        return val, out

    if base == "datetime":
        if not stripped or ("T" not in stripped and " " not in stripped):
            raise TypedSyntaxError(f"Invalid .datetime (expected ISO-8601): {stripped!r}")
        norm_in = stripped[:-1] + "+00:00" if stripped.endswith("Z") else stripped
        try:
            val = dt.datetime.fromisoformat(norm_in)
        except ValueError as exc:
            raise TypedSyntaxError(f"Invalid .datetime: {stripped!r}") from exc
        out = val.isoformat()
        if out.endswith("+00:00"):
            out = out[:-6] + "Z"
        return val, out

    if base == "duration":
        if not stripped:
            raise TypedSyntaxError("Empty .duration")
        m = _ISO_DURATION_RE.match(stripped)
        if not m or not any(m.groupdict().values()):
            raise TypedSyntaxError(f"Invalid ISO-8601 .duration: {stripped!r}")
        return stripped, stripped

    if base == "uuid":
        if not _UUID_RE.match(stripped):
            raise TypedSyntaxError(f"Invalid .uuid: {stripped!r}")
        u = uuid.UUID(stripped)
        return str(u), str(u)

    if base == "uri":
        if not stripped or any(ch.isspace() for ch in stripped):
            raise TypedSyntaxError(f"Invalid .uri: {stripped!r}")
        parsed = urllib.parse.urlsplit(stripped)
        if not parsed.scheme or not _URI_SCHEME_RE.match(parsed.scheme):
            raise TypedSyntaxError(f"URI missing valid scheme: {stripped!r}")
        if not (parsed.netloc or parsed.path or parsed.query or parsed.fragment):
            raise TypedSyntaxError(f"Incomplete URI: {stripped!r}")
        return stripped, stripped

    if base == "path":
        if not stripped or "\x00" in stripped:
            raise TypedSyntaxError(f"Invalid .path: {stripped!r}")
        return stripped, stripped

    raise TypedSyntaxError(f"Unsupported scalar type: {base}")


def _validate_ref(raw_text: str) -> tuple[Any, bytes]:
    stripped = raw_text.strip()
    if not stripped:
        raise TypedSyntaxError("Empty .ref value")
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise TypedSyntaxError(f"Invalid JSON .ref: {exc}") from exc
        if not isinstance(obj, dict) or not isinstance(obj.get("target"), str):
            raise TypedSyntaxError(".ref JSON object must contain string 'target'")
        target = obj["target"].strip()
        _validate_ref_target(target)
        obj["target"] = target
        return obj, (json.dumps(obj, indent=2, sort_keys=True) + "\n").encode("utf-8")
    _validate_ref_target(stripped)
    return stripped, (stripped + "\n").encode("utf-8")


def _validate_ref_target(target: str) -> None:
    if _UUID_RE.match(target):
        return
    if _WS_REF_RE.match(target):
        return
    raise TypedSyntaxError(
        f"Invalid .ref target {target!r} (expected object UUID or ws://<workspace>/<object-id>)"
    )


def _validate_json_item(elem_type: str, item: Any) -> Any:
    base, inner = parse_type_spec(elem_type)
    if base == "bool":
        if isinstance(item, bool):
            return item
        if isinstance(item, int) and item in (0, 1):
            return bool(item)
        if isinstance(item, str):
            return parse_bool_text(item)
        raise TypedSyntaxError(f"Expected bool element, got {type(item).__name__}")
    if base in INT_BOUNDS:
        if isinstance(item, bool) or not isinstance(item, int):
            raise TypedSyntaxError(f"Expected .{base} integer element, got {item!r}")
        lo, hi = INT_BOUNDS[base]
        if item < lo or item > hi:
            raise TypedRangeError(f"Element {item} out of range for .{base} [{lo}, {hi}]")
        return item
    if base in ("f32", "f64"):
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise TypedSyntaxError(f"Expected .{base} numeric element, got {item!r}")
        val, _ = _validate_scalar_text(base, repr(float(item)))
        return val
    if base == "dec":
        if isinstance(item, bool) or not isinstance(item, (int, float, str)):
            raise TypedSyntaxError(f"Expected .dec element, got {item!r}")
        _, canon = _validate_scalar_text("dec", str(item))
        return canon
    if base == "str":
        if not isinstance(item, str):
            raise TypedSyntaxError(f"Expected .str element, got {type(item).__name__}")
        return item
    if base == "bytes":
        if not isinstance(item, str):
            raise TypedSyntaxError("Expected string-encoded .bytes element in JSON container")
        return item
    if base in ("date", "time", "datetime", "duration", "uuid", "uri", "path"):
        if not isinstance(item, str):
            raise TypedSyntaxError(f"Expected .{base} string element, got {type(item).__name__}")
        _, canon = _validate_scalar_text(base, item)
        return canon
    if base == "ref":
        if isinstance(item, str):
            _validate_ref_target(item.strip())
            return item.strip()
        if isinstance(item, dict) and isinstance(item.get("target"), str):
            _validate_ref_target(item["target"].strip())
            return item
        raise TypedSyntaxError(f"Invalid .ref element: {item!r}")
    if base == "record":
        if not isinstance(item, dict):
            raise TypedSyntaxError(f"Expected .record object element, got {type(item).__name__}")
        return item
    if base == "dict":
        if not isinstance(item, dict):
            raise TypedSyntaxError(f"Expected .dict object element, got {type(item).__name__}")
        if inner:
            return {k: _validate_json_item(inner, v) for k, v in item.items()}
        return item
    if base == "list":
        if not isinstance(item, list):
            raise TypedSyntaxError(f"Expected .list array element, got {type(item).__name__}")
        if inner:
            return [_validate_json_item(inner, v) for v in item]
        return item
    if base == "set":
        if not isinstance(item, list):
            raise TypedSyntaxError(f"Expected .set array element, got {type(item).__name__}")
        return _validate_set_elements(item, inner)
    raise TypedSyntaxError(f"Unsupported container element type: {elem_type}")


def _validate_set_elements(items: list[Any], inner: str | None) -> list[Any]:
    validated = [_validate_json_item(inner, v) for v in items] if inner else list(items)
    seen: set[str] = set()
    for elem in validated:
        key = json.dumps(elem, sort_keys=True, separators=(",", ":"))
        if key in seen:
            raise TypedSyntaxError(f"Duplicate element in .set: {elem!r}")
        seen.add(key)
    return validated


def is_zip_bytes(raw: bytes) -> bool:
    """Return True if raw starts with a standard PKZIP signature."""
    return raw.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"))


def validate_and_normalize(type_name: str, raw: bytes) -> ValidationResult:
    """Validate raw bytes against an authoritative Civil type and return canonical form."""
    base, inner = parse_type_spec(type_name)

    if base in ("bytes", "file"):
        return ValidationResult(type_name=type_name, value=raw, canonical_bytes=raw)

    if base == "cwapp" and is_zip_bytes(raw):
        try:
            with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
                names = zf.namelist()
        except zipfile.BadZipFile as exc:
            raise TypedSyntaxError(f"Invalid packed .cwapp ZIP archive: {exc}") from exc
        for member in names:
            norm = member.replace("\\", "/")
            if norm.startswith("/") or ".." in norm.split("/"):
                raise TypedSyntaxError(f"Unsafe path in .cwapp archive: {member!r}")
        return ValidationResult(
            type_name=type_name,
            value={"packed": True, "entry_count": len(names)},
            canonical_bytes=raw,
        )

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TypedSyntaxError(f"Invalid UTF-8 for .{type_name}: {exc}") from exc

    if base == "str":
        return ValidationResult(type_name=type_name, value=text, canonical_bytes=raw)

    if base == "ref":
        val, canon = _validate_ref(text)
        return ValidationResult(type_name=type_name, value=val, canonical_bytes=canon)

    if base == "bool":
        val = parse_bool_text(text)
        return ValidationResult(
            type_name=type_name,
            value=val,
            canonical_bytes=b"1" if val else b"0",
        )

    if base in SCALAR_TYPES:
        val, canon_str = _validate_scalar_text(base, text)
        return ValidationResult(
            type_name=type_name,
            value=val,
            canonical_bytes=(canon_str + "\n").encode("utf-8"),
        )

    # JSON-backed composite types: list, set, dict, record, cwapp
    stripped = text.strip()
    if not stripped:
        if base == "cwapp":
            return ValidationResult(type_name=type_name, value={}, canonical_bytes=b"{}\n")
        raise TypedSyntaxError(f"Empty .{type_name} JSON payload")
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise TypedSyntaxError(f"Invalid JSON for .{type_name}: {exc}") from exc

    if base == "list":
        if not isinstance(parsed, list):
            raise TypedSyntaxError(f".{type_name} must be a JSON array")
        out_val = [_validate_json_item(inner, v) for v in parsed] if inner else parsed
    elif base == "set":
        if not isinstance(parsed, list):
            raise TypedSyntaxError(f".{type_name} must be a JSON array")
        out_val = _validate_set_elements(parsed, inner)
    elif base == "dict":
        if not isinstance(parsed, dict):
            raise TypedSyntaxError(f".{type_name} must be a JSON object")
        out_val = (
            {str(k): _validate_json_item(inner, v) for k, v in parsed.items()}
            if inner
            else parsed
        )
    elif base == "record":
        if not isinstance(parsed, dict):
            raise TypedSyntaxError(".record must be a JSON object")
        out_val = parsed
    elif base == "cwapp":
        if not isinstance(parsed, dict):
            raise TypedSyntaxError(".cwapp must be a JSON object")
        for key in ("folder", "target", "path"):
            if key in parsed and parsed[key] is not None:
                if not isinstance(parsed[key], str) or "\x00" in parsed[key]:
                    raise TypedSyntaxError(f".cwapp '{key}' must be a valid path/URI string")
        out_val = parsed
    else:
        raise TypedSyntaxError(f"Unsupported type: {type_name}")

    canon_bytes = (json.dumps(out_val, indent=2, sort_keys=True) + "\n").encode("utf-8")
    return ValidationResult(type_name=type_name, value=out_val, canonical_bytes=canon_bytes)


def check_partial_write(type_name: str, buf: bytes) -> None:
    """Fast-fail obviously invalid/out-of-range scalar writes during FUSE_WRITE.

    Ensures shell redirections like `echo 999999999999 > four.i32` fail directly in
    write(2) with ERANGE/EINVAL, while still allowing multi-chunk writes for valid
    prefixes and composite JSON types (which undergo complete validation on flush).
    """
    base, _ = parse_type_spec(type_name)
    if base in ("file", "bytes", "str", "list", "dict", "set", "record", "cwapp"):
        return

    try:
        text = buf.decode("utf-8")
    except UnicodeDecodeError as exc:
        # Allow incomplete trailing UTF-8 sequence if at very end (up to 3 bytes)
        if exc.end == len(buf) and (exc.end - exc.start) < 4:
            return
        raise TypedSyntaxError(f"Invalid UTF-8 for .{type_name}") from exc

    # If a newline has arrived, the scalar token is complete — validate fully now!
    if "\n" in text:
        validate_and_normalize(type_name, buf)
        return

    stripped = text.strip()
    if not stripped:
        return

    if base in INT_BOUNDS:
        if not _INT_PREFIX_RE.match(text):
            raise TypedSyntaxError(f"Invalid characters for .{base}: {stripped!r}")
        if stripped in ("+", "-"):
            if base.startswith("u") and stripped == "-":
                raise TypedRangeError(f"Negative value not allowed for unsigned .{base}")
            return
        val = int(stripped, 10)
        lo, hi = INT_BOUNDS[base]
        # Appending further decimal digits can only grow |val|, so already-out-of-range
        # values can never become valid!
        if val < lo or val > hi:
            raise TypedRangeError(f"Value {val} out of range for .{base} [{lo}, {hi}]")
        return

    if base == "bool":
        low = stripped.lower()
        if not any(tok.startswith(low) for tok in BOOL_ALL_STRINGS):
            raise TypedSyntaxError(f"Invalid .bool value: {stripped!r}")
        return

    # For other scalars (f32, f64, dec, date, time, datetime, duration, uuid, uri, path, ref),
    # reject excessively large bogus payloads immediately; otherwise validate fully at flush.
    if len(buf) > 65536:
        raise TypedSyntaxError(f"Scalar .{base} payload too large")


def convert_value(source_type: str, target_type: str, raw: bytes) -> ValidationResult:
    """Explicitly convert a validated value from source_type to target_type."""
    src = validate_and_normalize(source_type, raw)
    if source_type == target_type:
        return src

    src_base, _ = parse_type_spec(source_type)
    dst_base, dst_inner = parse_type_spec(target_type)

    try:
        if dst_base == "bytes":
            return ValidationResult(target_type, src.canonical_bytes, src.canonical_bytes)
        if dst_base == "str":
            txt = src.canonical_bytes.decode("utf-8", errors="replace").rstrip("\n")
            return validate_and_normalize(target_type, (txt + "\n").encode("utf-8"))

        # Direct re-parse from canonical text works for most scalar-to-scalar conversions
        if dst_base in INT_BOUNDS:
            if src_base in ("f32", "f64", "dec"):
                dval = decimal.Decimal(str(src.value))
                if dval != dval.to_integral_value():
                    raise TypedConversionError(
                        f"Cannot losslessly convert fractional {src.value} to .{dst_base}"
                    )
                return validate_and_normalize(target_type, str(int(dval)).encode("utf-8"))
            if src_base == "bool":
                return validate_and_normalize(target_type, (b"1" if src.value else b"0"))
            return validate_and_normalize(target_type, src.canonical_bytes)

        if dst_base in ("f32", "f64", "dec"):
            if src_base == "bool":
                return validate_and_normalize(target_type, b"1" if src.value else b"0")
            return validate_and_normalize(target_type, src.canonical_bytes)

        if dst_base == "bool":
            if (src_base in INT_BOUNDS or src_base in ("f32", "f64", "dec")) and src.value in (0, 1):
                return validate_and_normalize(target_type, b"1" if src.value else b"0")
            return validate_and_normalize(target_type, src.canonical_bytes)

        if dst_base in ("list", "set") and src_base in ("list", "set"):
            return validate_and_normalize(target_type, json.dumps(src.value).encode("utf-8"))

        if dst_base in ("dict", "record", "cwapp") and src_base in ("dict", "record", "cwapp"):
            return validate_and_normalize(target_type, json.dumps(src.value).encode("utf-8"))

        # Fallback: attempt parsing canonical text as target type
        return validate_and_normalize(target_type, src.canonical_bytes)
    except TypedValueError:
        raise
    except Exception as exc:
        raise TypedConversionError(
            f"Cannot convert from {source_type} to {target_type}: {exc}"
        ) from exc


def extract_ref_targets(type_name: str, parsed_value: Any) -> list[str]:
    """Extract reference target strings (UUID or ws://<ws>/<id>) from .ref objects."""
    base, inner = parse_type_spec(type_name)
    targets: list[str] = []
    if base == "ref":
        if isinstance(parsed_value, str):
            targets.append(parsed_value)
        elif isinstance(parsed_value, dict) and isinstance(parsed_value.get("target"), str):
            targets.append(parsed_value["target"])
    elif base == "cwapp" and isinstance(parsed_value, dict):
        for key in ("folder", "target"):
            val = parsed_value.get(key)
            if isinstance(val, str):
                cand = val.strip()
                if _UUID_RE.match(cand) or _WS_REF_RE.match(cand):
                    targets.append(cand)
    elif base in ("list", "set") and inner == "ref" and isinstance(parsed_value, list):
        for item in parsed_value:
            targets.extend(extract_ref_targets("ref", item))
    elif base == "dict" and inner == "ref" and isinstance(parsed_value, dict):
        for item in parsed_value.values():
            targets.extend(extract_ref_targets("ref", item))
    return targets


def format_bounds_hint(type_name: str) -> str:
    """Human-readable constraint hint for CLI and GTK4 Inspector UI."""
    base, inner = parse_type_spec(type_name)
    if base in INT_BOUNDS:
        lo, hi = INT_BOUNDS[base]
        return f"Integer range: [{lo}, {hi}]"
    if base == "bool":
        return "Boolean: stored as 0 or 1 (accepts 0/1, true/false, yes/no, on/off)"
    if base in ("f32", "f64"):
        return f"Finite IEEE-754 {base} floating-point number"
    if base == "dec":
        return "Exact finite decimal number"
    if base == "date":
        return "ISO-8601 date (YYYY-MM-DD)"
    if base == "time":
        return "ISO-8601 time (HH:MM:SS[.ffffff][Z|±HH:MM])"
    if base == "datetime":
        return "ISO-8601 datetime (YYYY-MM-DDTHH:MM:SS[Z|±HH:MM])"
    if base == "duration":
        return "ISO-8601 duration (e.g. PT1H30M, P2D)"
    if base == "uuid":
        return "Canonical UUID (xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx)"
    if base == "uri":
        return "RFC 3986 URI (e.g. https://..., ws://<workspace>/<id>)"
    if base == "path":
        return "POSIX path string"
    if base == "ref":
        return "Object UUID or ws://<workspace>/<object-id> (or JSON {\"target\": ...})"
    if base == "cwapp":
        return "Civil application bundle (unpacked JSON launcher stub or packed ZIP archive)"
    if base in ("list", "set", "dict", "record"):
        if inner:
            return f"JSON {base} with elements of type {inner}"
        return f"JSON {base}"
    if base == "file":
        return "Arbitrary OS file (streamed, optional .cws.dict sidecar metadata)"
    if base == "bytes":
        return "Raw binary payload"
    return "UTF-8 string"
