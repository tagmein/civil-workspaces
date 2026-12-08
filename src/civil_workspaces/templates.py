"""Catalog of GNOME Files templates for all Civil Workspaces types."""

from __future__ import annotations

import datetime as dt
import os
import uuid
from dataclasses import dataclass

from .types import infer_type_from_filename, validate_and_normalize


@dataclass(frozen=True)
class CivilTemplate:
    group: str  # Subfolder under ~/Templates/Civil ("" for top-level under Civil/)
    filename: str
    label: str
    type_name: str | None
    content: bytes


def _build_templates() -> tuple[CivilTemplate, ...]:
    items = [
        # Common primitives directly under Civil/
        CivilTemplate("", "Boolean.bool", "Boolean (.bool)", "bool", b"0"),
        CivilTemplate("", "String.str", "String (.str)", "str", b""),
        CivilTemplate("", "Raw Bytes.bytes", "Raw Bytes (.bytes)", "bytes", b""),
        CivilTemplate("", "Application.cwapp", "Civil Application (.cwapp)", "cwapp", b"{}\n"),
        # Integers
        CivilTemplate("Integers", "Signed 8-bit.i8", "Signed 8-bit (.i8)", "i8", b"0\n"),
        CivilTemplate("Integers", "Signed 16-bit.i16", "Signed 16-bit (.i16)", "i16", b"0\n"),
        CivilTemplate("Integers", "Signed 32-bit.i32", "Signed 32-bit (.i32)", "i32", b"0\n"),
        CivilTemplate("Integers", "Signed 64-bit.i64", "Signed 64-bit (.i64)", "i64", b"0\n"),
        CivilTemplate("Integers", "Signed 128-bit.i128", "Signed 128-bit (.i128)", "i128", b"0\n"),
        CivilTemplate("Integers", "Unsigned 8-bit.u8", "Unsigned 8-bit (.u8)", "u8", b"0\n"),
        CivilTemplate("Integers", "Unsigned 16-bit.u16", "Unsigned 16-bit (.u16)", "u16", b"0\n"),
        CivilTemplate("Integers", "Unsigned 32-bit.u32", "Unsigned 32-bit (.u32)", "u32", b"0\n"),
        CivilTemplate("Integers", "Unsigned 64-bit.u64", "Unsigned 64-bit (.u64)", "u64", b"0\n"),
        CivilTemplate("Integers", "Unsigned 128-bit.u128", "Unsigned 128-bit (.u128)", "u128", b"0\n"),
        # Decimals & Floats
        CivilTemplate("Decimals & Floats", "Float 32-bit.f32", "Float 32-bit (.f32)", "f32", b"0.0\n"),
        CivilTemplate("Decimals & Floats", "Float 64-bit.f64", "Float 64-bit (.f64)", "f64", b"0.0\n"),
        CivilTemplate("Decimals & Floats", "Exact Decimal.dec", "Exact Decimal (.dec)", "dec", b"0\n"),
        # Temporal
        CivilTemplate("Temporal", "Date.date", "Date (.date)", "date", b"2026-01-01\n"),
        CivilTemplate("Temporal", "Time.time", "Time (.time)", "time", b"00:00:00Z\n"),
        CivilTemplate("Temporal", "DateTime.datetime", "DateTime (.datetime)", "datetime", b"2026-01-01T00:00:00Z\n"),
        CivilTemplate("Temporal", "Duration.duration", "Duration (.duration)", "duration", b"PT0S\n"),
        # Locators
        CivilTemplate("Locators", "UUID.uuid", "UUID (.uuid)", "uuid", b"00000000-0000-0000-0000-000000000000\n"),
        CivilTemplate("Locators", "URI.uri", "URI (.uri)", "uri", b"https://example.com\n"),
        CivilTemplate("Locators", "Path.path", "POSIX Path (.path)", "path", b"/\n"),
        # Composites & References
        CivilTemplate("Composites", "List.list", "List (.list)", "list", b"[]\n"),
        CivilTemplate("Composites", "Typed List (i32).i32.list", "Typed List of i32 (.i32.list)", "list<i32>", b"[]\n"),
        CivilTemplate("Composites", "Set.set", "Set (.set)", "set", b"[]\n"),
        CivilTemplate("Composites", "Dictionary.dict", "Dictionary (.dict)", "dict", b"{}\n"),
        CivilTemplate("Composites", "Record.record", "Record (.record)", "record", b"{}\n"),
        CivilTemplate(
            "Composites",
            "Reference.ref",
            "Workspace Reference (.ref)",
            "ref",
            b"00000000-0000-0000-0000-000000000000\n",
        ),
        # System Mount (staged preview so dropping into System/Mounts/ previews safely first)
        CivilTemplate(
            "System",
            "Mount Preview.mount.staged",
            "Staged Mount Definition (.mount.staged)",
            None,
            (
                b"# Edit virtual & source, then rename without .staged to apply\n"
                b"virtual: /example\n"
                b"source: ~/Documents/example\n"
                b"adapter: filesystem\n"
                b"permissions: rw\n"
                b"write_authority: workspace\n"
                b"conflict_policy: fail_on_conflict\n"
            ),
        ),
    ]
    return tuple(items)


CIVIL_TEMPLATES: tuple[CivilTemplate, ...] = _build_templates()


def dynamic_initial_content(tmpl: CivilTemplate) -> bytes:
    """Return fresh dynamic defaults (current date/time, new UUID) for interactive creation."""
    if tmpl.type_name == "uuid":
        return (str(uuid.uuid4()) + "\n").encode("utf-8")
    if tmpl.type_name == "date":
        return (dt.date.today().isoformat() + "\n").encode("utf-8")
    if tmpl.type_name == "datetime":
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        return (now + "\n").encode("utf-8")
    return tmpl.content


def resolve_templates_dir(home_dir: str) -> str:
    """Resolve XDG_TEMPLATES_DIR from user-dirs.dirs or fall back to <home>/Templates."""
    user_dirs = os.path.join(home_dir, ".config", "user-dirs.dirs")
    if os.path.isfile(user_dirs):
        try:
            with open(user_dirs, encoding="utf-8") as fh:
                for line in fh:
                    s = line.strip()
                    if s.startswith("XDG_TEMPLATES_DIR="):
                        val = s.split("=", 1)[1].strip().strip('"').strip("'")
                        val = val.replace("$HOME", home_dir)
                        if val:
                            return os.path.abspath(val)
        except OSError:
            pass
    return os.path.join(home_dir, "Templates")


def install_civil_templates(home_dir: str) -> list[str]:
    """Install organized Civil type templates into <XDG_TEMPLATES_DIR>/Civil/."""
    templates_root = resolve_templates_dir(home_dir)
    civil_dir = os.path.join(templates_root, "Civil")
    written: list[str] = []
    for tmpl in CIVIL_TEMPLATES:
        # Sanity-check every typed template before writing
        if tmpl.type_name is not None:
            inferred = infer_type_from_filename(tmpl.filename)
            assert inferred == tmpl.type_name, f"Template mismatch: {tmpl.filename} -> {inferred}"
            validate_and_normalize(tmpl.type_name, tmpl.content)
        out_dir = os.path.join(civil_dir, tmpl.group) if tmpl.group else civil_dir
        os.makedirs(out_dir, exist_ok=True)
        dst = os.path.join(out_dir, tmpl.filename)
        with open(dst, "wb") as fh:
            fh.write(tmpl.content)
        written.append(dst)
    return written
