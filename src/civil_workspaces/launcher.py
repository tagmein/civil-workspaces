"""Civil Launcher — pure-data GTK4/Libadwaita/Cairo runtime and multi-workspace launcher."""

from __future__ import annotations

import argparse
import hashlib
import math
import os
import re
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # noqa: E402
import pyinotify  # noqa: E402

from . import DBUS_IFACE, DBUS_NAME, DBUS_PATH
from .about import present_about_dialog
from .cli import open_in_files
from .launcher_model import (
    CWAPP_SUFFIX,
    BlockNode,
    ChainNode,
    RenderContext,
    SessionManager,
    SessionSummary,
    StateTree,
    StyleSpec,
    WindowConfig,
    acquire_packed_cwapp_runtime,
    clean_app_stem,
    format_civil_text,
    inspect_app_sessions,
    is_packed_cwapp,
    list_recent_launches,
    load_ui_tree,
    pack_folder_as_cwapp,
    record_recent_launch,
    release_packed_cwapp_runtime,
    resolve_cwapp_target,
    resolve_launch_plan,
    resolve_window_config,
    summarize_folder_for_pack,
    sync_packed_cwapp_runtime,
    unpack_cwapp_to_folder,
)
from .launcher_rules import ensure_defaults, eval_expr, execute_action, load_rules, run_projections
from .manager import default_workspaces_root

_UI_SOURCE_NAMES = frozenset({"View.chain", "UI.chain", "view.chain.dict", "view.dict", "Components"})
_RULES_SOURCE_NAMES = frozenset({"rules.dict", "Rules"})
_RGBA_RE = re.compile(r"^rgba?\(\s*([0-9.]+)\s*,\s*([0-9.]+)\s*,\s*([0-9.]+)(?:\s*,\s*([0-9.]+))?\s*\)$")


@dataclass
class ProjectedBlock:
    node_key: str
    kind: str
    text: str
    placeholder: str
    value: Any
    commands: list[dict[str, Any]]
    bind: str | None
    action: str | None
    action_args: dict[str, Any]
    on_submit: str | None
    logical_width: int
    logical_height: int
    min_value: float
    max_value: float
    step: float
    style: StyleSpec
    ctx: RenderContext


@dataclass
class ProjectedChain:
    node_key: str
    direction: str
    scroll: bool
    style: StyleSpec
    children: list["ProjectedChain | ProjectedBlock"] = field(default_factory=list)


def _eval_condition(cond: Any, state: StateTree, ctx: RenderContext) -> bool:
    if cond is None:
        return True
    if isinstance(cond, bool):
        return cond
    if isinstance(cond, str):
        return bool(state.read_ref(cond, ctx, default=False))
    if isinstance(cond, dict):
        if any(k.startswith("$") for k in cond.keys()):
            return bool(eval_expr(cond, state, ctx))
        if "path" in cond:
            val = state.read_ref(str(cond["path"]), ctx, default=None)
            if "eq" in cond:
                return val == cond["eq"]
            if "ne" in cond:
                return val != cond["ne"]
            if "gt" in cond:
                return val is not None and val > cond["gt"]
            if "gte" in cond:
                return val is not None and val >= cond["gte"]
            if "lt" in cond:
                return val is not None and val < cond["lt"]
            if "lte" in cond:
                return val is not None and val <= cond["lte"]
            return bool(val)
    return bool(cond)


class LauncherEngine:
    """Headless Civil Launcher controller managing session state, rules, and UI projection."""

    def __init__(
        self,
        app_dir: str,
        *,
        requested_session: str | None = None,
        new_session: bool = False,
        workspaces_root: str | None = None,
        record_launch: bool = True,
    ) -> None:
        raw_abs = os.path.abspath(os.path.expanduser(app_dir))
        self._packed_inst_fd: int | None = None
        if is_packed_cwapp(raw_abs):
            self.app_dir, self._temp_bundle_root, self._packed_inst_fd = (
                acquire_packed_cwapp_runtime(raw_abs)
            )
            self.launch_source_path = raw_abs
            self.packed_cwapp_path: str | None = raw_abs
        else:
            folder_abs = resolve_cwapp_target(raw_abs, workspaces_root=workspaces_root)
            self.app_dir = folder_abs
            self.launch_source_path = folder_abs
            self._temp_bundle_root = None
            self.packed_cwapp_path = None
        self.session_mgr: SessionManager | None = None

        try:
            bootstrap_state = StateTree(self.app_dir)
            self.ui_root = load_ui_tree(self.app_dir, bootstrap_state)
            base_cfg = resolve_window_config(self.app_dir, ui_root=self.ui_root)

            self.session_mgr = SessionManager(self.app_dir)
            self.session_id, self.session_dir = self.session_mgr.claim(
                session_mode=base_cfg.session_mode,
                requested_session=requested_session,
                new_session=new_session,
            )
            self.state = StateTree(self.app_dir, self.session_dir)
            self.ui_root = load_ui_tree(self.app_dir, self.state)
            self.window_config: WindowConfig = resolve_window_config(
                self.app_dir, self.session_dir, self.ui_root
            )
            self.rules: dict[str, Any] = load_rules(self.app_dir, self.state)
            ensure_defaults(self.rules, self.state)
            self._projection_targets: set[str] = self._compute_projection_targets()
        except BaseException:
            if self.session_mgr is not None:
                self.session_mgr.release()
            if self.packed_cwapp_path and self._packed_inst_fd is not None:
                release_packed_cwapp_runtime(
                    self.packed_cwapp_path, self._packed_inst_fd, sync_back=False
                )
                self._packed_inst_fd = None
                self._temp_bundle_root = None
            raise

        if record_launch:
            try:
                record_recent_launch(
                    self.launch_source_path,
                    self.window_config.title,
                    self.window_config.session_mode,
                    workspaces_root=workspaces_root,
                )
            except OSError:
                pass

    def sync_packed_bundle(self) -> None:
        if self.packed_cwapp_path and os.path.isdir(self.app_dir):
            self.state.flush_pending_writes()
            try:
                sync_packed_cwapp_runtime(self.app_dir, self.packed_cwapp_path)
            except OSError:
                pass

    def _compute_projection_targets(self) -> set[str]:
        targets: set[str] = set()
        ctx = self.state.default_context()
        for proj in self.rules.get("projections") or []:
            if isinstance(proj, dict) and proj.get("target"):
                try:
                    targets.add(self.state.resolve_fs_path(str(proj["target"]), ctx))
                except ValueError:
                    pass
        return targets

    def dispatch_action(
        self,
        action_name: str,
        args: dict[str, Any] | None = None,
        ctx: RenderContext | None = None,
    ) -> bool:
        active_ctx = ctx or self.state.default_context()
        eval_args = (
            {k: eval_expr(v, self.state, active_ctx) for k, v in args.items()}
            if args
            else None
        )
        handled = execute_action(action_name, eval_args, self.rules, self.state, active_ctx)
        if handled:
            self._projection_targets = self._compute_projection_targets()
            if self.packed_cwapp_path and not self.state.has_pending_writes():
                self.sync_packed_bundle()
        return handled

    def dispatch_key(self, key_name: str) -> bool:
        bindings = self.rules.get("key_bindings") or {}
        binding = bindings.get(key_name)
        if binding is None and len(key_name) == 1:
            binding = bindings.get(key_name.lower()) or bindings.get(key_name.upper())
        if binding is None:
            return False
        if isinstance(binding, str):
            return self.dispatch_action(binding)
        if isinstance(binding, dict) and binding.get("action"):
            return self.dispatch_action(str(binding["action"]), binding.get("args"))
        return False

    def set_bound_value(
        self,
        bind_expr: str,
        value: Any,
        ctx: RenderContext | None = None,
        *,
        debounce_ms: int = 0,
    ) -> None:
        self.state.write_value(bind_expr, value, ctx, debounce_ms=debounce_ms)
        run_projections(self.rules, self.state)
        if self.packed_cwapp_path and debounce_ms == 0 and not self.state.has_pending_writes():
            self.sync_packed_bundle()

    def project_ui(self) -> ProjectedChain | ProjectedBlock:
        ctx = self.state.default_context()
        res = self._project_node(self.ui_root, ctx, self.ui_root.node_id)
        if res is None:
            return ProjectedChain(
                node_key="empty_root",
                direction="vertical",
                scroll=False,
                style=StyleSpec(),
                children=[],
            )
        return res

    def _project_node(
        self,
        node: ChainNode | BlockNode,
        ctx: RenderContext,
        key_prefix: str,
    ) -> ProjectedChain | ProjectedBlock | None:
        node_ctx = ctx
        if node.props:
            merged_props = dict(ctx.props)
            merged_props.update(node.props)
            node_ctx = ctx.with_props(merged_props)

        if not _eval_condition(node.visible_when, self.state, node_ctx):
            return None

        style = StyleSpec.from_dict(node.raw_style) if node.raw_style else node.style
        style_dict = {f.name: getattr(style, f.name) for f in style.__dataclass_fields__.values()}
        for s_key in (
            "bg",
            "color",
            "border_color",
            "font_weight",
            "font_family",
            "align",
            "justify",
            "text_align",
        ):
            s_val = style_dict.get(s_key)
            if isinstance(s_val, str) and "{" in s_val:
                style_dict[s_key] = self.state.interpolate_text(s_val, node_ctx)
        if style.strikethrough_when is not None:
            style_dict["strikethrough"] = style.strikethrough or _eval_condition(
                style.strikethrough_when, self.state, node_ctx
            )
        style = StyleSpec(**style_dict)

        if isinstance(node, BlockNode):
            bound_val = (
                self.state.read_ref(node.bind, node_ctx, default=None) if node.bind else None
            )
            if node.text:
                text = self.state.interpolate_text(node.text, node_ctx)
            elif node.bind and node.kind == "text":
                text = format_civil_text(bound_val)
            else:
                text = ""
            placeholder = self.state.interpolate_text(node.placeholder, node_ctx)

            val: Any = bound_val
            commands: list[dict[str, Any]] = []
            if node.kind == "checkbox":
                val = bool(bound_val)
            elif node.kind == "input":
                val = format_civil_text(bound_val)
            elif node.kind == "number":
                try:
                    val = float(bound_val) if bound_val is not None else 0.0
                except (TypeError, ValueError):
                    val = 0.0
            elif node.kind == "canvas":
                commands = bound_val if isinstance(bound_val, list) else []

            return ProjectedBlock(
                node_key=key_prefix,
                kind=node.kind,
                text=text,
                placeholder=placeholder,
                value=val,
                commands=commands,
                bind=node.bind,
                action=node.action,
                action_args=dict(node.action_args),
                on_submit=node.on_submit,
                logical_width=node.logical_width,
                logical_height=node.logical_height,
                min_value=node.min_value,
                max_value=node.max_value,
                step=node.step,
                style=style,
                ctx=node_ctx,
            )

        # ChainNode
        projected_children: list[ProjectedChain | ProjectedBlock] = []
        if node.for_each:
            items = self.state.list_items(node.for_each, node_ctx)
            if not items and node.empty_text:
                projected_children.append(
                    ProjectedBlock(
                        node_key=f"{key_prefix}__empty",
                        kind="text",
                        text=self.state.interpolate_text(node.empty_text, node_ctx),
                        placeholder="",
                        value=None,
                        commands=[],
                        bind=None,
                        action=None,
                        action_args={},
                        on_submit=None,
                        logical_width=660,
                        logical_height=480,
                        min_value=0.0,
                        max_value=0.0,
                        step=1.0,
                        style=StyleSpec(color="#8e8a9c", padding=16, text_align="center", align="center"),
                        ctx=node_ctx,
                    )
                )
            else:
                for item_val, item_name, idx in items:
                    item_ctx = node_ctx.with_item(item_val, item_name, idx)
                    for c in node.children:
                        child_key = f"{key_prefix}[{item_name}]__{c.node_id}"
                        proj = self._project_node(c, item_ctx, child_key)
                        if proj is not None:
                            projected_children.append(proj)
        else:
            for c in node.children:
                child_key = f"{key_prefix}__{c.node_id}"
                proj = self._project_node(c, node_ctx, child_key)
                if proj is not None:
                    projected_children.append(proj)

        return ProjectedChain(
            node_key=key_prefix,
            direction=node.direction,
            scroll=node.scroll,
            style=style,
            children=projected_children,
        )

    def _is_relevant_external_change(self, changed_path: str) -> str | None:
        abs_p = os.path.abspath(changed_path)
        if os.path.basename(abs_p) == "pid.u32":
            return None
        if self.window_config.session_mode == "isolated":
            sessions_root = os.path.join(self.app_dir.rstrip("/"), "Sessions")
            sess_prefix = self.session_dir.rstrip("/") + "/"
            if abs_p == sessions_root or (
                abs_p.startswith(sessions_root + "/")
                and abs_p != self.session_dir
                and not abs_p.startswith(sess_prefix)
            ):
                return None
        if self.state.is_self_write(abs_p):
            return None
        return abs_p

    def reload_external_changes(self, changed_paths: list[str]) -> bool:
        """Invalidate caches for all changed paths and reload UI/rules/projections once."""
        relevant: list[str] = []
        for changed_path in changed_paths:
            abs_p = self._is_relevant_external_change(changed_path)
            if abs_p is not None:
                relevant.append(abs_p)
        if not relevant:
            return False

        app_prefix = self.app_dir.rstrip("/") + "/"
        ui_or_meta_changed = False
        rules_changed = False
        for abs_p in relevant:
            self.state.invalidate_path(abs_p)
            rel = abs_p[len(app_prefix) :] if abs_p.startswith(app_prefix) else ""
            top = rel.split("/", 1)[0] if rel else ""
            if (
                top in _UI_SOURCE_NAMES
                or top.startswith(("window.", "name.", "session."))
                or abs_p.endswith(".cws.dict")
            ):
                ui_or_meta_changed = True
            if top in _RULES_SOURCE_NAMES:
                rules_changed = True

        if ui_or_meta_changed:
            self.ui_root = load_ui_tree(self.app_dir, self.state)
            self.window_config = resolve_window_config(
                self.app_dir, self.session_dir, self.ui_root
            )
        if rules_changed:
            self.rules = load_rules(self.app_dir, self.state)
            self._projection_targets = self._compute_projection_targets()

        if any(abs_p not in self._projection_targets for abs_p in relevant):
            run_projections(self.rules, self.state)
            self._projection_targets = self._compute_projection_targets()
        return True

    def reload_external_change(self, changed_path: str) -> bool:
        """Invalidate caches and reload UI/rules/projections when files change on disk."""
        return self.reload_external_changes([changed_path])

    def shutdown(self) -> None:
        self.state.flush_pending_writes()
        if self.session_mgr is not None:
            self.session_mgr.release()
        if self.packed_cwapp_path:
            if self._packed_inst_fd is not None:
                release_packed_cwapp_runtime(
                    self.packed_cwapp_path, self._packed_inst_fd, sync_back=True
                )
                self._packed_inst_fd = None
            else:
                self.sync_packed_bundle()
            self._temp_bundle_root = None


# ----------------------------------------------------------------------
# Cairo 2D Renderer & GTK4 CSS Helpers
# ----------------------------------------------------------------------


def _parse_rgba(color_str: str | None) -> tuple[float, float, float, float]:
    if not color_str:
        return (0.0, 0.0, 0.0, 0.0)
    s = color_str.strip()
    if s.startswith("#"):
        hx = s[1:]
        if len(hx) == 3:
            hx = "".join(ch * 2 for ch in hx) + "ff"
        elif len(hx) == 6:
            hx = hx + "ff"
        if len(hx) == 8:
            try:
                r = int(hx[0:2], 16) / 255.0
                g = int(hx[2:4], 16) / 255.0
                b = int(hx[4:6], 16) / 255.0
                a = int(hx[6:8], 16) / 255.0
                return (r, g, b, a)
            except ValueError:
                pass
    m = _RGBA_RE.match(s)
    if m:
        r = min(1.0, float(m.group(1)) / 255.0)
        g = min(1.0, float(m.group(2)) / 255.0)
        b = min(1.0, float(m.group(3)) / 255.0)
        a = float(m.group(4)) if m.group(4) is not None else 1.0
        return (r, g, b, a)
    return (1.0, 1.0, 1.0, 1.0)


def _cairo_rounded_rect(cr: Any, x: float, y: float, w: float, h: float, r: float) -> None:
    radius = max(0.0, min(r, w / 2.0, h / 2.0))
    if radius <= 0.0:
        cr.rectangle(x, y, w, h)
        return
    cr.new_sub_path()
    cr.arc(x + w - radius, y + radius, radius, -math.pi / 2.0, 0.0)
    cr.arc(x + w - radius, y + h - radius, radius, 0.0, math.pi / 2.0)
    cr.arc(x + radius, y + h - radius, radius, math.pi / 2.0, math.pi)
    cr.arc(x + radius, y + radius, radius, math.pi, 3.0 * math.pi / 2.0)
    cr.close_path()


def _render_draw_commands(
    cr: Any,
    width: int,
    height: int,
    commands: list[dict[str, Any]],
    logical_w: int,
    logical_h: int,
    fallback_bg: str | None = None,
) -> None:
    if width <= 0 or height <= 0:
        return
    lw = max(1.0, float(logical_w))
    lh = max(1.0, float(logical_h))

    bg_color = fallback_bg
    for cmd in commands:
        if isinstance(cmd, dict) and cmd.get("op") == "clear" and cmd.get("color"):
            bg_color = str(cmd["color"])
            break
    if bg_color:
        cr.set_source_rgba(*_parse_rgba(bg_color))
        cr.rectangle(0, 0, width, height)
        cr.fill()

    scale = min(width / lw, height / lh)
    tx = (width - lw * scale) / 2.0
    ty = (height - lh * scale) / 2.0

    cr.save()
    cr.translate(tx, ty)
    cr.scale(scale, scale)

    for cmd in commands:
        if not isinstance(cmd, dict):
            continue
        op = cmd.get("op")
        if op == "clear":
            continue
        if op == "rect":
            _cairo_rounded_rect(
                cr,
                float(cmd.get("x", 0)),
                float(cmd.get("y", 0)),
                float(cmd.get("w", 0)),
                float(cmd.get("h", 0)),
                float(cmd.get("radius", 0)),
            )
            _fill_and_stroke(cr, cmd)
        elif op == "circle":
            cr.new_sub_path()
            cr.arc(
                float(cmd.get("cx", 0)),
                float(cmd.get("cy", 0)),
                max(0.5, float(cmd.get("r", 1))),
                0.0,
                2.0 * math.pi,
            )
            cr.close_path()
            _fill_and_stroke(cr, cmd)
        elif op == "ellipse":
            cx = float(cmd.get("cx", 0))
            cy = float(cmd.get("cy", 0))
            rx = max(0.5, float(cmd.get("rx", 1)))
            ry = max(0.5, float(cmd.get("ry", 1)))
            cr.save()
            cr.translate(cx, cy)
            cr.scale(rx, ry)
            cr.new_sub_path()
            cr.arc(0.0, 0.0, 1.0, 0.0, 2.0 * math.pi)
            cr.restore()
            _fill_and_stroke(cr, cmd)
        elif op == "line":
            cr.move_to(float(cmd.get("x1", 0)), float(cmd.get("y1", 0)))
            cr.line_to(float(cmd.get("x2", 0)), float(cmd.get("y2", 0)))
            if cmd.get("stroke") or cmd.get("fill"):
                cr.set_source_rgba(*_parse_rgba(cmd.get("stroke") or cmd.get("fill")))
                cr.set_line_width(float(cmd.get("stroke_width", 2.0)))
                cr.set_line_cap(1)
                cr.stroke()
            else:
                cr.new_path()
        elif op == "polygon":
            pts = cmd.get("points") or []
            if len(pts) >= 2:
                cr.move_to(float(pts[0][0]), float(pts[0][1]))
                for px, py in pts[1:]:
                    cr.line_to(float(px), float(py))
                cr.close_path()
                _fill_and_stroke(cr, cmd)
        elif op == "text":
            txt = str(cmd.get("text", ""))
            if not txt:
                continue
            cr.select_font_face(
                str(cmd.get("font_family", "Sans")),
                0,
                1 if cmd.get("bold") else 0,
            )
            cr.set_font_size(float(cmd.get("font_size", 14.0)))
            ext = cr.text_extents(txt)
            x = float(cmd.get("x", 0)) - (ext.width / 2.0 + ext.x_bearing)
            y = float(cmd.get("y", 0)) - (ext.height / 2.0 + ext.y_bearing)
            cr.set_source_rgba(*_parse_rgba(cmd.get("fill", "#ffffff")))
            cr.move_to(x, y)
            cr.show_text(txt)

    cr.restore()


def _fill_and_stroke(cr: Any, cmd: dict[str, Any]) -> None:
    has_fill = bool(cmd.get("fill"))
    has_stroke = bool(cmd.get("stroke"))
    if has_fill:
        cr.set_source_rgba(*_parse_rgba(str(cmd["fill"])))
        if has_stroke:
            cr.fill_preserve()
        else:
            cr.fill()
    if has_stroke:
        cr.set_source_rgba(*_parse_rgba(str(cmd["stroke"])))
        cr.set_line_width(float(cmd.get("stroke_width", 1.5)))
        cr.stroke()
    elif not has_fill:
        cr.new_path()


def _style_to_css_props(style: StyleSpec, is_button: bool = False) -> str:
    decls: list[str] = []
    if style.bg:
        if is_button:
            decls.append("background-image: none;")
        decls.append(f"background-color: {style.bg};")
    if style.color:
        decls.append(f"color: {style.color};")
    if style.radius > 0:
        decls.append(f"border-radius: {int(style.radius)}px;")
    if style.border_width > 0:
        bcol = style.border_color or "currentColor"
        decls.append(f"border: {int(style.border_width)}px solid {bcol};")

    pad_top = style.padding_y if style.padding_y is not None else style.padding
    pad_bottom = style.padding_y if style.padding_y is not None else style.padding
    pad_left = style.padding_x if style.padding_x is not None else style.padding
    pad_right = style.padding_x if style.padding_x is not None else style.padding
    if any(p > 0 for p in (pad_top, pad_right, pad_bottom, pad_left)):
        decls.append(f"padding: {int(pad_top)}px {int(pad_right)}px {int(pad_bottom)}px {int(pad_left)}px;")

    if style.font_size:
        decls.append(f"font-size: {int(style.font_size)}px;")
    if style.font_weight:
        decls.append(f"font-weight: {style.font_weight};")
    if style.font_family:
        decls.append(f"font-family: {style.font_family};")
    if style.italic:
        decls.append("font-style: italic;")
    if style.strikethrough:
        decls.append("text-decoration-line: line-through;")
    return " ".join(decls)


def _gtk_align(val: str) -> Gtk.Align:
    mapping = {
        "fill": Gtk.Align.FILL,
        "start": Gtk.Align.START,
        "center": Gtk.Align.CENTER,
        "end": Gtk.Align.END,
    }
    return mapping.get(val.lower(), Gtk.Align.FILL)


def _gtk_justify(val: str) -> Gtk.Justification:
    mapping = {
        "left": Gtk.Justification.LEFT,
        "center": Gtk.Justification.CENTER,
        "right": Gtk.Justification.RIGHT,
    }
    return mapping.get(val.lower(), Gtk.Justification.LEFT)


# ----------------------------------------------------------------------
# pyinotify Recursive App Watcher
# ----------------------------------------------------------------------


class _AppFsHandler(pyinotify.ProcessEvent):
    def my_init(self, callback: Any) -> None:
        self._callback = callback

    def process_default(self, event: pyinotify.Event) -> None:
        if not event.pathname:
            return
        if "/System/" in event.pathname or event.pathname.endswith("/System"):
            return
        name = os.path.basename(event.pathname)
        if not name or name.startswith(".") or name.endswith(("~", ".tmp", ".swp", ".part")):
            return
        if (
            (event.mask & pyinotify.IN_CREATE)
            and not (
                event.mask
                & (
                    pyinotify.IN_CLOSE_WRITE
                    | pyinotify.IN_MOVED_TO
                    | pyinotify.IN_DELETE
                    | pyinotify.IN_MOVED_FROM
                )
            )
            and not getattr(event, "dir", False)
        ):
            return
        if event.mask & (
            pyinotify.IN_CLOSE_WRITE
            | pyinotify.IN_MOVED_TO
            | pyinotify.IN_CREATE
            | pyinotify.IN_DELETE
            | pyinotify.IN_MOVED_FROM
        ):
            self._callback(event.pathname)


def build_new_window_command(
    app_dir: str | None = None,
    *,
    requested_session: str | None = None,
    new_session: bool = False,
    workspaces_root: str | None = None,
    extra_args: list[str] | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Build a self-contained command and environment to spawn an independent Civil Launcher process."""
    src_dir = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    repo_root = os.path.dirname(src_dir)
    bin_script = os.path.join(repo_root, "bin", "civil-launcher")
    if os.path.isfile(bin_script) and os.access(bin_script, os.X_OK):
        cmd = [bin_script]
    else:
        cmd = [sys.executable, "-m", "civil_workspaces.launcher"]

    if extra_args is not None:
        cmd.extend(extra_args)
    else:
        if workspaces_root:
            ws_abs = os.path.abspath(os.path.expanduser(workspaces_root))
            if ws_abs != os.path.abspath(default_workspaces_root()):
                cmd.extend(["--root", ws_abs])
        if app_dir is not None:
            cmd.append(os.path.abspath(os.path.expanduser(app_dir)))
            if requested_session:
                cmd.extend(["--session", requested_session])
            if new_session:
                cmd.append("--new-session")

    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    parts = [p for p in existing_pp.split(os.pathsep) if p]
    if src_dir not in parts:
        env["PYTHONPATH"] = os.pathsep.join([src_dir, *parts]) if parts else src_dir
    return cmd, env


def compute_fullscreen_top_bar_reveal(
    *,
    is_fullscreen: bool,
    currently_revealed: bool,
    pointer_y: float | None,
    bar_height: int,
    menu_open: bool,
) -> bool:
    """Determine whether the auto-hiding top bar should be revealed in fullscreen mode."""
    if not is_fullscreen:
        return True
    if menu_open:
        return True
    if pointer_y is None:
        return False
    reveal_zone = 36.0
    keep_zone = float(max(54, bar_height + 6))
    if currently_revealed:
        return pointer_y <= keep_zone
    return pointer_y <= reveal_zone


@dataclass
class _WidgetRecord:
    node_key: str
    kind: str
    outer_widget: Gtk.Widget
    primary_widget: Gtk.Widget
    style_class: str | None = None
    children: list["_WidgetRecord"] = field(default_factory=list)


class LauncherWindow(Adw.ApplicationWindow):
    """Live GTK4 + Libadwaita window supporting Home launcher mode and reactive Civil folder apps."""

    def __init__(
        self,
        app: Adw.Application,
        engine: LauncherEngine | None = None,
        *,
        workspaces_root: str | None = None,
        initial_session_target: str | None = None,
    ) -> None:
        self.engine: LauncherEngine | None = engine
        self.workspaces_root = os.path.abspath(
            os.path.expanduser(workspaces_root or default_workspaces_root())
        )
        self._pending_session_target: str | None = (
            os.path.abspath(os.path.expanduser(initial_session_target))
            if initial_session_target
            else None
        )
        cfg = engine.window_config if engine is not None else None
        init_title = cfg.title if cfg else "Civil Launcher"
        init_w = cfg.width if cfg else 720
        init_h = cfg.height if cfg else 560
        init_resiz = cfg.resizable if cfg else True

        super().__init__(application=app, title=init_title)
        self.set_default_size(init_w, init_h)
        self.set_resizable(init_resiz)

        self._syncing_widgets = False
        self._css_provider = Gtk.CssProvider()
        self._last_css = ""
        self._root_record: _WidgetRecord | None = None
        self._pending_refresh_id: int | None = None
        self._debounce_timer_id: int | None = None
        self._home_refresh_id: int | None = None
        self._pending_fs_paths: set[str] = set()
        self._fs_lock = threading.Lock()
        self._last_pointer_y: float | None = None
        self._root_monitor: Gio.FileMonitor | None = None
        self._dbus_conn: Gio.DBusConnection | None = None
        self._dbus_sub_id: int | None = None

        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(),
            self._css_provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

        self.toast_overlay = Adw.ToastOverlay()
        self.set_content(self.toast_overlay)

        self.toolbar_view = Adw.ToolbarView()
        self.toast_overlay.set_child(self.toolbar_view)

        self.header = Adw.HeaderBar()
        self.window_title = Adw.WindowTitle(title=init_title, subtitle=self._subtitle_text())
        self.header.set_title_widget(self.window_title)
        self.toolbar_view.add_top_bar(self.header)

        # Left header menu button (Home at top, New Window, Open Folder..., and Session Switcher)
        self.menu_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.menu_box.set_margin_top(6)
        self.menu_box.set_margin_bottom(6)
        self.menu_box.set_margin_start(6)
        self.menu_box.set_margin_end(6)

        self.menu_popover = Gtk.Popover()
        self.menu_popover.set_has_arrow(True)
        self.menu_popover.set_child(self.menu_box)
        self.menu_popover.connect("show", self._populate_menu_popover)
        self.menu_popover.connect("closed", self._on_menu_active_changed)

        self.menu_btn = Gtk.MenuButton(icon_name="open-menu-symbolic")
        self.menu_btn.set_tooltip_text("Menu (Home, New Window, Open Folder, Sessions)")
        self.menu_btn.set_popover(self.menu_popover)
        self.menu_btn.connect("notify::active", self._on_menu_active_changed)
        self.header.pack_start(self.menu_btn)

        # Right header controls: Fullscreen immediately to the left of Open in Files
        end_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.fullscreen_btn = Gtk.Button.new_from_icon_name("view-fullscreen-symbolic")
        self.fullscreen_btn.set_tooltip_text("Toggle Fullscreen (F11)")
        self.fullscreen_btn.connect("clicked", self._on_toggle_fullscreen)
        end_box.append(self.fullscreen_btn)

        self.open_btn = Gtk.Button.new_from_icon_name("folder-open-symbolic")
        self.open_btn.set_tooltip_text("Open folder in Files")
        self.open_btn.connect("clicked", self._on_open_in_files)
        end_box.append(self.open_btn)
        self.header.pack_end(end_box)

        self.root_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.root_container.set_vexpand(True)
        self.root_container.set_hexpand(True)
        self.toolbar_view.set_content(self.root_container)

        key_ctrl = Gtk.EventControllerKey()
        key_ctrl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        key_ctrl.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key_ctrl)

        motion_ctrl = Gtk.EventControllerMotion()
        motion_ctrl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        motion_ctrl.connect("motion", self._on_pointer_motion)
        motion_ctrl.connect("leave", self._on_pointer_leave)
        self.add_controller(motion_ctrl)

        self.connect("notify::fullscreened", self._on_fullscreen_changed)
        self.connect("notify::is-active", self._on_window_active_changed)
        self.connect("close-request", self._on_close_request)

        self._wm: pyinotify.WatchManager | None = None
        self._notifier: pyinotify.ThreadedNotifier | None = None
        self._start_workspace_monitors()

        if self.engine is not None:
            self._start_watcher()
            self.render_ui()
        elif self._pending_session_target is not None:
            self.render_session_picker_page(self._pending_session_target)
        else:
            self.render_home()

    def _toast(self, msg: str) -> None:
        self.toast_overlay.add_toast(Adw.Toast.new(msg))

    def _subtitle_text(self) -> str:
        if self.engine is None:
            return "Select a session" if self._pending_session_target is not None else "Home"
        if self.engine.window_config.session_mode == "isolated":
            return f"session: {self.engine.session_id}"
        return "shared state"

    def _on_open_in_files(self, *_args: Any) -> None:
        if self.engine is None:
            if self._pending_session_target is not None:
                target = (
                    os.path.dirname(self._pending_session_target)
                    if os.path.isfile(self._pending_session_target)
                    else self._pending_session_target
                )
            else:
                target = self.workspaces_root
        elif self.engine.packed_cwapp_path:
            target = os.path.dirname(self.engine.packed_cwapp_path)
        else:
            target = self.engine.app_dir
        open_in_files(target)

    # ------------------------------------------------------------------
    # Workspace D-Bus / Mount Monitors (Keeps Home Synced with Mounts)
    # ------------------------------------------------------------------

    def _start_workspace_monitors(self) -> None:
        try:
            os.makedirs(self.workspaces_root, exist_ok=True)
            gfile = Gio.File.new_for_path(self.workspaces_root)
            self._root_monitor = gfile.monitor_directory(
                Gio.FileMonitorFlags.WATCH_MOVES, None
            )
            self._root_monitor.connect("changed", self._on_root_dir_changed)
        except Exception:
            self._root_monitor = None

        try:
            self._dbus_conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            self._dbus_sub_id = self._dbus_conn.signal_subscribe(
                DBUS_NAME,
                DBUS_IFACE,
                "WorkspacesChanged",
                DBUS_PATH,
                None,
                Gio.DBusSignalFlags.NONE,
                self._on_dbus_workspaces_changed,
            )
        except Exception:
            self._dbus_conn = None
            self._dbus_sub_id = None

    def _stop_workspace_monitors(self) -> None:
        if self._home_refresh_id is not None:
            GLib.source_remove(self._home_refresh_id)
            self._home_refresh_id = None
        if self._root_monitor is not None:
            self._root_monitor.cancel()
            self._root_monitor = None
        if self._dbus_conn is not None and self._dbus_sub_id is not None:
            try:
                self._dbus_conn.signal_unsubscribe(self._dbus_sub_id)
            except Exception:
                pass
            self._dbus_sub_id = None
        self._dbus_conn = None

    def _on_root_dir_changed(
        self,
        _monitor: Gio.FileMonitor,
        _file: Gio.File,
        _other_file: Gio.File | None,
        _event_type: Gio.FileMonitorEvent,
    ) -> None:
        if self.engine is None:
            self._schedule_home_refresh(delay_ms=150)

    def _on_dbus_workspaces_changed(self, *_args: Any) -> None:
        if self.engine is None:
            self._schedule_home_refresh(delay_ms=60)

    def _on_window_active_changed(self, *_args: Any) -> None:
        if self.is_active() and self.engine is None:
            self._schedule_home_refresh(delay_ms=50)

    def _schedule_home_refresh(self, delay_ms: int = 80) -> None:
        if self._home_refresh_id is not None:
            GLib.source_remove(self._home_refresh_id)
        self._home_refresh_id = GLib.timeout_add(delay_ms, self._run_scheduled_home_refresh)

    def _run_scheduled_home_refresh(self) -> bool:
        self._home_refresh_id = None
        if self.engine is None:
            if self._pending_session_target is not None:
                self.render_session_picker_page(self._pending_session_target)
            else:
                self.render_home()
        return GLib.SOURCE_REMOVE

    # ------------------------------------------------------------------
    # Per-App File Watcher & Debounce Timers
    # ------------------------------------------------------------------

    def _stop_watcher(self) -> None:
        if self._notifier is not None:
            try:
                self._notifier.stop()
            except Exception:
                pass
            self._notifier = None
        self._wm = None

    def _stop_timers(self) -> None:
        if self._pending_refresh_id is not None:
            GLib.source_remove(self._pending_refresh_id)
            self._pending_refresh_id = None
        if self._debounce_timer_id is not None:
            GLib.source_remove(self._debounce_timer_id)
            self._debounce_timer_id = None
        with self._fs_lock:
            self._pending_fs_paths.clear()

    def _start_watcher(self) -> None:
        if self.engine is None:
            return
        try:
            self._wm = pyinotify.WatchManager()
            handler = _AppFsHandler(callback=self._queue_fs_change)
            self._notifier = pyinotify.ThreadedNotifier(self._wm, handler)
            self._notifier.daemon = True
            mask = (
                pyinotify.IN_CLOSE_WRITE
                | pyinotify.IN_MOVED_TO
                | pyinotify.IN_CREATE
                | pyinotify.IN_DELETE
                | pyinotify.IN_MOVED_FROM
            )
            self._wm.add_watch(self.engine.app_dir, mask, rec=True, auto_add=True, quiet=True)
            self._notifier.start()
        except Exception:
            self._wm = None
            self._notifier = None

    def _queue_fs_change(self, path: str) -> None:
        with self._fs_lock:
            self._pending_fs_paths.add(path)
            if self._pending_refresh_id is None:
                self._pending_refresh_id = GLib.idle_add(self._process_fs_changes)

    def _process_fs_changes(self) -> bool:
        with self._fs_lock:
            paths = list(self._pending_fs_paths)
            self._pending_fs_paths.clear()
            self._pending_refresh_id = None

        if self.engine is None:
            return GLib.SOURCE_REMOVE

        changed = self.engine.reload_external_changes(paths)
        if changed:
            cfg = self.engine.window_config
            self.set_title(cfg.title)
            self.window_title.set_title(cfg.title)
            self.window_title.set_subtitle(self._subtitle_text())
            self.render_ui()
            self._ensure_debounce_timer()
        return GLib.SOURCE_REMOVE

    def _ensure_debounce_timer(self) -> None:
        if self.engine is None or not self.engine.state.has_pending_writes():
            return
        if self._debounce_timer_id is not None:
            return
        delay = self.engine.state.next_pending_delay_ms() or 30
        self._debounce_timer_id = GLib.timeout_add(delay, self._flush_debounced_writes)

    def _flush_debounced_writes(self) -> bool:
        self._debounce_timer_id = None
        if self.engine is None:
            return GLib.SOURCE_REMOVE
        self.engine.state.flush_due_writes()
        if self.engine.state.has_pending_writes():
            self._ensure_debounce_timer()
        elif self.engine.packed_cwapp_path:
            self.engine.sync_packed_bundle()
        return GLib.SOURCE_REMOVE

    # ------------------------------------------------------------------
    # Top Bar Menu, Home View, Folder/Session Switcher & Fullscreen
    # ------------------------------------------------------------------

    def _make_menu_button(
        self,
        label_text: str,
        callback: Any,
        *,
        sensitive: bool = True,
        tooltip: str | None = None,
    ) -> Gtk.Button:
        btn = Gtk.Button()
        btn.add_css_class("flat")
        lbl = Gtk.Label(label=label_text, xalign=0.0)
        btn.set_child(lbl)
        btn.set_sensitive(sensitive)
        if tooltip:
            btn.set_tooltip_text(tooltip)
        btn.connect("clicked", callback)
        return btn

    def _populate_menu_popover(self, *_args: Any) -> None:
        while (child := self.menu_box.get_first_child()) is not None:
            self.menu_box.remove(child)

        def _go_home(_btn: Gtk.Button) -> None:
            self.menu_popover.popdown()
            self.switch_to_home()

        def _launch_new(_btn: Gtk.Button) -> None:
            self.menu_popover.popdown()
            target = (
                self.engine.launch_source_path
                if self.engine is not None
                else self._pending_session_target
            )
            self._launch_new_window(target)

        def _open_folder(_btn: Gtk.Button) -> None:
            self.menu_popover.popdown()
            self._open_folder_dialog()

        def _open_cwapp(_btn: Gtk.Button) -> None:
            self.menu_popover.popdown()
            self._open_cwapp_dialog()

        home_lbl = (
            "● Home"
            if (self.engine is None and self._pending_session_target is None)
            else "Home"
        )
        self.menu_box.append(
            self._make_menu_button(
                home_lbl,
                _go_home,
                tooltip="Return to Civil Launcher Home",
            )
        )
        self.menu_box.append(
            self._make_menu_button(
                "New Window",
                _launch_new,
                tooltip="Launch a second independent Civil Launcher window",
            )
        )
        self.menu_box.append(
            self._make_menu_button(
                "Open Folder…",
                _open_folder,
                tooltip="Open another Civil folder or switch sessions",
            )
        )
        self.menu_box.append(
            self._make_menu_button(
                "Open .cwapp…",
                _open_cwapp,
                tooltip="Open a packed or unpacked .cwapp application bundle",
            )
        )

        if self.engine is not None and self.engine.window_config.session_mode == "isolated":
            sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
            sep.set_margin_top(4)
            sep.set_margin_bottom(4)
            self.menu_box.append(sep)

            hdr = Gtk.Label(label="Sessions", xalign=0.0)
            hdr.add_css_class("dim-label")
            hdr.add_css_class("caption")
            hdr.set_margin_start(8)
            hdr.set_margin_end(8)
            hdr.set_margin_top(2)
            hdr.set_margin_bottom(2)
            self.menu_box.append(hdr)

            app_dir = self.engine.app_dir
            launch_target = self.engine.launch_source_path
            _, sessions = inspect_app_sessions(
                app_dir,
                current_session_dir=self.engine.session_dir,
                workspaces_root=self.workspaces_root,
            )
            for s in sessions:
                if s.is_current:
                    txt = f"● {s.session_id} — {s.subtitle}"
                elif s.in_use_by_other:
                    txt = f"  {s.session_id} — Live · {s.subtitle}"
                else:
                    txt = f"  {s.session_id} — {s.subtitle}"

                def _pick_session(_btn: Gtk.Button, sid: str = s.session_id, cur: bool = s.is_current) -> None:
                    self.menu_popover.popdown()
                    if not cur:
                        self.switch_to_app(launch_target, requested_session=sid)

                self.menu_box.append(
                    self._make_menu_button(
                        txt,
                        _pick_session,
                        sensitive=True,
                    )
                )

            def _new_sess(_btn: Gtk.Button) -> None:
                self.menu_popover.popdown()
                self.switch_to_app(launch_target, new_session=True)

            self.menu_box.append(self._make_menu_button("+ New Session", _new_sess))

        about_sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        about_sep.set_margin_top(4)
        about_sep.set_margin_bottom(4)
        self.menu_box.append(about_sep)

        def _show_about(_btn: Gtk.Button) -> None:
            self.menu_popover.popdown()
            present_about_dialog(self, workspaces_root=self.workspaces_root)

        self.menu_box.append(
            self._make_menu_button(
                "About Civil Workspaces…",
                _show_about,
                tooltip="Show version, architecture details, and live diagnostics",
            )
        )

    def _launch_new_window(self, target_dir: str | None = None) -> None:
        cmd, env = build_new_window_command(
            target_dir,
            workspaces_root=self.workspaces_root,
        )
        try:
            subprocess.Popen(cmd, env=env)
        except OSError as exc:
            self._toast(f"Failed to launch new window: {exc}")

    def _open_folder_dialog(self) -> None:
        dlg = Gtk.FileDialog()
        dlg.set_title("Open Civil Application Folder")
        if self.engine is not None:
            parent_dir = os.path.dirname(self.engine.app_dir)
            init_dir = parent_dir if os.path.isdir(parent_dir) else self.engine.app_dir
        elif self._pending_session_target is not None:
            parent_dir = os.path.dirname(self._pending_session_target)
            init_dir = parent_dir if os.path.isdir(parent_dir) else self.workspaces_root
        else:
            init_dir = self.workspaces_root
        if os.path.isdir(init_dir):
            dlg.set_initial_folder(Gio.File.new_for_path(init_dir))
        dlg.select_folder(self, None, self._on_folder_dialog_done)

    def _on_folder_dialog_done(self, dlg: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
        try:
            gfile = dlg.select_folder_finish(result)
        except GLib.Error:
            return
        if gfile is None:
            return
        folder_path = gfile.get_path()
        if folder_path:
            self.open_folder_with_session_prompt(folder_path)

    def _open_cwapp_dialog(self) -> None:
        dlg = Gtk.FileDialog()
        dlg.set_title("Open Civil Application (.cwapp)")
        flt = Gtk.FileFilter()
        flt.set_name("Civil Applications (*.cwapp)")
        flt.add_pattern("*.cwapp")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(flt)
        dlg.set_filters(filters)
        if self.engine is not None:
            parent_dir = os.path.dirname(self.engine.launch_source_path)
            init_dir = parent_dir if os.path.isdir(parent_dir) else self.workspaces_root
        elif self._pending_session_target is not None:
            parent_dir = os.path.dirname(self._pending_session_target)
            init_dir = parent_dir if os.path.isdir(parent_dir) else self.workspaces_root
        else:
            init_dir = self.workspaces_root
        if os.path.isdir(init_dir):
            dlg.set_initial_folder(Gio.File.new_for_path(init_dir))
        dlg.open(self, None, self._on_cwapp_dialog_done)

    def _on_cwapp_dialog_done(self, dlg: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
        try:
            gfile = dlg.open_finish(result)
        except GLib.Error:
            return
        if gfile is None:
            return
        file_path = gfile.get_path()
        if file_path:
            self.open_folder_with_session_prompt(file_path)

    def open_folder_with_session_prompt(self, folder_path: str) -> None:
        raw_abs = os.path.abspath(os.path.expanduser(folder_path))
        if not os.path.exists(raw_abs):
            self._toast(f"Not found: {raw_abs}")
            return
        cur_sess_dir = self.engine.session_dir if self.engine is not None else None
        try:
            launch_target = (
                raw_abs
                if is_packed_cwapp(raw_abs)
                else resolve_cwapp_target(raw_abs, workspaces_root=self.workspaces_root)
            )
            cfg, sessions = inspect_app_sessions(
                launch_target,
                current_session_dir=cur_sess_dir,
                workspaces_root=self.workspaces_root,
            )
        except Exception as exc:
            self._toast(f"Could not inspect folder: {exc}")
            return

        if cfg.session_mode != "isolated":
            self.switch_to_app(launch_target)
            return
        self._present_session_picker_dialog(launch_target, cfg, sessions)

    def render_session_picker_page(self, folder_path: str) -> None:
        """Render the in-window session selection page when launching a sessioned folder/.cwapp."""
        self._pending_session_target = os.path.abspath(os.path.expanduser(folder_path))
        try:
            cfg, sessions = inspect_app_sessions(
                self._pending_session_target,
                workspaces_root=self.workspaces_root,
            )
        except Exception as exc:
            self._toast(f"Could not inspect folder sessions: {exc}")
            self.switch_to_home()
            return

        self._root_record = None
        while (child := self.root_container.get_first_child()) is not None:
            self.root_container.remove(child)

        self.set_title(cfg.title)
        self.window_title.set_title(cfg.title)
        self.window_title.set_subtitle("Select a session")
        self.set_resizable(cfg.resizable)
        if not self.is_fullscreen():
            self.set_default_size(cfg.width, cfg.height)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_vexpand(True)
        scroll.set_hexpand(True)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(520)
        clamp.set_margin_top(24)
        clamp.set_margin_bottom(24)
        clamp.set_margin_start(16)
        clamp.set_margin_end(16)
        scroll.set_child(clamp)

        grp = Adw.PreferencesGroup()
        grp.set_title(f"{cfg.title} Sessions")
        grp.set_description(
            "Choose a session to open (opening the same session in multiple windows syncs live) or start a new one"
        )
        clamp.set_child(grp)

        target_for_launch = self._pending_session_target
        suggested_assigned = False
        for s in sessions:
            sub = f"Active now (live sync) · {s.subtitle}" if s.in_use_by_other else s.subtitle
            row = Adw.ActionRow(title=s.session_id, subtitle=sub)
            row.set_use_markup(False)

            btn_label = "Open (Live)" if s.in_use_by_other else "Open"
            btn = Gtk.Button(label=btn_label)
            btn.set_valign(Gtk.Align.CENTER)
            if not suggested_assigned:
                btn.add_css_class("suggested-action")
                suggested_assigned = True
            btn.connect(
                "clicked",
                lambda _b, sid=s.session_id, p=target_for_launch: self.switch_to_app(
                    p, requested_session=sid
                ),
            )
            row.add_suffix(btn)
            grp.add(row)

        new_row = Adw.ActionRow(
            title="Start New Session",
            subtitle="Create an independent fresh session folder",
        )
        new_row.set_use_markup(False)
        new_btn = Gtk.Button(label="New Session")
        new_btn.set_valign(Gtk.Align.CENTER)
        if not sessions:
            new_btn.add_css_class("suggested-action")
        new_btn.connect(
            "clicked",
            lambda _b, p=target_for_launch: self.switch_to_app(p, new_session=True),
        )
        new_row.add_suffix(new_btn)
        grp.add(new_row)

        self.root_container.append(scroll)
        self.set_focus(None)

    def _present_session_picker_dialog(
        self, folder_path: str, cfg: WindowConfig, sessions: list[SessionSummary]
    ) -> None:
        dialog = Adw.Dialog(title=f"Select Session — {cfg.title}")
        dialog.set_content_width(480)
        dialog.set_content_height(390)

        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_vexpand(True)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(460)
        clamp.set_margin_top(14)
        clamp.set_margin_bottom(14)
        clamp.set_margin_start(14)
        clamp.set_margin_end(14)
        scroll.set_child(clamp)

        grp = Adw.PreferencesGroup()
        grp.set_title(f"{cfg.title} Sessions")
        grp.set_description(
            "Choose a session to open (opening the same session in multiple windows syncs live) or start a new one"
        )
        clamp.set_child(grp)

        suggested_assigned = False

        for s in sessions:
            if s.is_current:
                sub = f"Current session · {s.subtitle}"
            elif s.in_use_by_other:
                sub = f"Active now (live sync) · {s.subtitle}"
            else:
                sub = s.subtitle
            row = Adw.ActionRow(title=s.session_id, subtitle=sub)
            row.set_use_markup(False)

            btn_label = "Current" if s.is_current else ("Open (Live)" if s.in_use_by_other else "Open")
            btn = Gtk.Button(label=btn_label)
            btn.set_valign(Gtk.Align.CENTER)
            if not suggested_assigned and not s.is_current:
                btn.add_css_class("suggested-action")
                suggested_assigned = True
            btn.connect(
                "clicked",
                lambda _b, sid=s.session_id, cur=s.is_current: (
                    dialog.close(),
                    None if cur else self.switch_to_app(folder_path, requested_session=sid),
                ),
            )
            row.add_suffix(btn)
            grp.add(row)

        new_row = Adw.ActionRow(
            title="Start New Session",
            subtitle="Create an independent fresh session folder",
        )
        new_row.set_use_markup(False)
        new_btn = Gtk.Button(label="New Session")
        new_btn.set_valign(Gtk.Align.CENTER)
        if not sessions:
            new_btn.add_css_class("suggested-action")
        new_btn.connect(
            "clicked",
            lambda _b: (
                dialog.close(),
                self.switch_to_app(folder_path, new_session=True),
            ),
        )
        new_row.add_suffix(new_btn)
        grp.add(new_row)

        tv.set_content(scroll)
        dialog.set_child(tv)
        dialog.present(self)

    def switch_to_home(self) -> None:
        """Close any running Civil folder engine and display Civil Launcher Home."""
        self._stop_timers()
        self._stop_watcher()
        self._pending_session_target = None
        if self.engine is not None:
            self.engine.shutdown()
            self.engine = None

        self._root_record = None
        while (child := self.root_container.get_first_child()) is not None:
            self.root_container.remove(child)

        self.set_title("Civil Launcher")
        self.window_title.set_title("Civil Launcher")
        self.set_resizable(True)
        if not self.is_fullscreen():
            self.set_default_size(720, 560)

        self.render_home()
        self.set_focus(None)

    def render_home(self) -> None:
        """Render recently launched Civil folders across currently mounted workspaces."""
        self._root_record = None
        while (child := self.root_container.get_first_child()) is not None:
            self.root_container.remove(child)

        try:
            mounted_names, entries = list_recent_launches(self.workspaces_root)
        except Exception as exc:
            self._toast(f"Failed to load launcher recents: {exc}")
            mounted_names, entries = [], []

        if mounted_names:
            self.window_title.set_subtitle(f"Home · {', '.join(mounted_names)}")
        else:
            self.window_title.set_subtitle("Home · no mounted workspaces")

        if not entries:
            status = Adw.StatusPage()
            status.set_icon_name("applications-system-symbolic")
            status.set_title("Civil Launcher")
            if mounted_names:
                status.set_description(
                    f"Mounted workspace(s): {', '.join(mounted_names)}.\n"
                    "Open a Civil folder to launch it — recently launched folders from mounted workspaces appear here."
                )
            else:
                status.set_description(
                    "No mounted Civil workspaces are active.\n"
                    "Mount a workspace from the top bar or open any folder directly."
                )
            open_btn = Gtk.Button(label="Open Folder…")
            open_btn.add_css_class("suggested-action")
            open_btn.add_css_class("pill")
            open_btn.set_halign(Gtk.Align.CENTER)
            open_btn.connect("clicked", lambda *_: self._open_folder_dialog())
            status.set_child(open_btn)
            status.set_vexpand(True)
            status.set_hexpand(True)
            self.root_container.append(status)
            return

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_vexpand(True)
        scroll.set_hexpand(True)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(680)
        clamp.set_margin_top(20)
        clamp.set_margin_bottom(20)
        clamp.set_margin_start(16)
        clamp.set_margin_end(16)
        scroll.set_child(clamp)

        grp = Adw.PreferencesGroup()
        grp.set_title("Recently Launched Folders")
        grp.set_description(
            f"Showing apps from mounted workspace(s): {', '.join(mounted_names)} "
            "(unmount a workspace to hide its apps)"
        )

        hdr_open_btn = Gtk.Button(label="Open Folder…")
        hdr_open_btn.set_valign(Gtk.Align.CENTER)
        hdr_open_btn.connect("clicked", lambda *_: self._open_folder_dialog())
        grp.set_header_suffix(hdr_open_btn)

        for entry in entries:
            mode_lbl = "isolated sessions" if entry.session_mode == "isolated" else "shared state"
            row = Adw.ActionRow(
                title=entry.title,
                subtitle=f"{entry.workspace} · {entry.virtual_path} · {mode_lbl}",
            )
            row.set_use_markup(False)

            launch_btn = Gtk.Button(label="Launch")
            launch_btn.set_valign(Gtk.Align.CENTER)
            launch_btn.add_css_class("suggested-action")
            launch_btn.connect(
                "clicked",
                lambda _b, p=entry.host_path: self.open_folder_with_session_prompt(p),
            )
            row.add_suffix(launch_btn)

            new_win_btn = Gtk.Button.new_from_icon_name("window-new-symbolic")
            new_win_btn.set_valign(Gtk.Align.CENTER)
            new_win_btn.set_tooltip_text("Launch in a new window")
            new_win_btn.connect(
                "clicked",
                lambda _b, p=entry.host_path: self._launch_new_window(p),
            )
            row.add_suffix(new_win_btn)

            grp.add(row)

        clamp.set_child(grp)
        self.root_container.append(scroll)

    def switch_to_app(
        self,
        folder_path: str,
        *,
        requested_session: str | None = None,
        new_session: bool = False,
    ) -> bool:
        """Switch the active Civil folder and/or session inside this same window."""
        target_raw = os.path.abspath(os.path.expanduser(folder_path))
        if not os.path.exists(target_raw):
            self._toast(f"Not found: {target_raw}")
            return False

        if (
            self.engine is not None
            and not new_session
            and target_raw in (self.engine.launch_source_path, self.engine.app_dir)
            and (requested_session is None or requested_session == self.engine.session_id)
        ):
            return True

        prev_app = self.engine.launch_source_path if self.engine is not None else None
        prev_session = (
            self.engine.session_id
            if self.engine is not None and self.engine.window_config.session_mode == "isolated"
            else None
        )

        self._stop_timers()
        self._stop_watcher()
        if self.engine is not None:
            self.engine.shutdown()
            self.engine = None

        try:
            self.engine = LauncherEngine(
                target_raw,
                requested_session=requested_session,
                new_session=new_session,
                workspaces_root=self.workspaces_root,
            )
            self._pending_session_target = None
        except Exception as exc:
            self._toast(f"Could not switch folder/session: {exc}")
            if prev_app:
                try:
                    self.engine = LauncherEngine(
                        prev_app,
                        requested_session=prev_session,
                        workspaces_root=self.workspaces_root,
                    )
                    self._start_watcher()
                    self.render_ui()
                    return False
                except Exception:
                    pass
            if self._pending_session_target is not None:
                self.render_session_picker_page(self._pending_session_target)
            else:
                self.switch_to_home()
            return False

        self._root_record = None
        while (child := self.root_container.get_first_child()) is not None:
            self.root_container.remove(child)

        cfg = self.engine.window_config
        self.set_title(cfg.title)
        self.window_title.set_title(cfg.title)
        self.window_title.set_subtitle(self._subtitle_text())
        self.set_resizable(cfg.resizable)
        if not self.is_fullscreen():
            self.set_default_size(cfg.width, cfg.height)

        self._start_watcher()
        self.render_ui()
        self.set_focus(None)
        return True

    def _sync_fullscreen_top_bar(self) -> None:
        is_fs = self.is_fullscreen()
        menu_open = bool(self.menu_btn.get_active() or self.menu_popover.get_visible())
        reveal = compute_fullscreen_top_bar_reveal(
            is_fullscreen=is_fs,
            currently_revealed=self.toolbar_view.get_reveal_top_bars(),
            pointer_y=self._last_pointer_y,
            bar_height=self.toolbar_view.get_top_bar_height(),
            menu_open=menu_open,
        )
        self.toolbar_view.set_reveal_top_bars(reveal)

    def _on_fullscreen_changed(self, *_args: Any) -> None:
        is_fs = self.is_fullscreen()
        if is_fs:
            self.fullscreen_btn.set_icon_name("view-restore-symbolic")
            self.fullscreen_btn.set_tooltip_text("Exit Fullscreen (F11)")
            self.toolbar_view.set_extend_content_to_top_edge(True)
            self.toolbar_view.set_top_bar_style(Adw.ToolbarStyle.RAISED)
            self._last_pointer_y = None
            self._sync_fullscreen_top_bar()
        else:
            self.fullscreen_btn.set_icon_name("view-fullscreen-symbolic")
            self.fullscreen_btn.set_tooltip_text("Toggle Fullscreen (F11)")
            self.toolbar_view.set_extend_content_to_top_edge(False)
            self.toolbar_view.set_top_bar_style(Adw.ToolbarStyle.FLAT)
            self.toolbar_view.set_reveal_top_bars(True)

    def _on_toggle_fullscreen(self, *_args: Any) -> None:
        if self.is_fullscreen():
            self.unfullscreen()
        else:
            self.fullscreen()

    def _on_pointer_motion(self, _ctrl: Gtk.EventControllerMotion, _x: float, y: float) -> None:
        self._last_pointer_y = y
        if self.is_fullscreen():
            self._sync_fullscreen_top_bar()

    def _on_pointer_leave(self, _ctrl: Gtk.EventControllerMotion) -> None:
        self._last_pointer_y = None
        if self.is_fullscreen():
            self._sync_fullscreen_top_bar()

    def _on_menu_active_changed(self, *_args: Any) -> None:
        if self.is_fullscreen():
            self._sync_fullscreen_top_bar()

    def _on_key_pressed(
        self, _ctrl: Gtk.EventControllerKey, keyval: int, _keycode: int, _state: Gdk.ModifierType
    ) -> bool:
        key_name = Gdk.keyval_name(keyval)
        if key_name == "F11":
            self._on_toggle_fullscreen()
            return True
        focus = self.get_focus()
        if key_name == "Escape" and self.is_fullscreen() and not isinstance(focus, Gtk.Editable):
            self.unfullscreen()
            return True
        if isinstance(focus, Gtk.Editable):
            return False
        if not key_name or self.engine is None:
            return False
        if self.engine.dispatch_key(key_name):
            self.render_ui()
            self._ensure_debounce_timer()
            return True
        return False

    def _on_close_request(self, _win: Gtk.Window) -> bool:
        self._stop_timers()
        self._stop_watcher()
        self._stop_workspace_monitors()
        if self.engine is not None:
            self.engine.shutdown()
            self.engine = None
        return False

    # ------------------------------------------------------------------
    # Declarative UI Projection -> Keyed GTK4 Widget Reconciliation
    # ------------------------------------------------------------------

    def render_ui(self) -> None:
        if self.engine is None:
            if self._pending_session_target is not None:
                self.render_session_picker_page(self._pending_session_target)
            else:
                self.render_home()
            return
        projected = self.engine.project_ui()
        css_rules: dict[str, str] = {}
        self._collect_css(projected, css_rules)
        css_text = "\n".join(f".{cls} {{ {body} }}" for cls, body in sorted(css_rules.items()) if body)
        if css_text != self._last_css:
            self._css_provider.load_from_string(css_text)
            self._last_css = css_text

        self._syncing_widgets = True
        try:
            if self._root_record is None or not self._can_reuse_record(self._root_record, projected):
                child = self.root_container.get_first_child()
                while child is not None:
                    nxt = child.get_next_sibling()
                    self.root_container.remove(child)
                    child = nxt
                self._root_record = self._create_record(projected)
                self.root_container.append(self._root_record.outer_widget)
            else:
                self._update_record(self._root_record, projected)
        finally:
            self._syncing_widgets = False

    def _style_class_for(self, style: StyleSpec, is_button: bool = False) -> tuple[str | None, str]:
        body = _style_to_css_props(style, is_button=is_button)
        if not body:
            return None, ""
        digest = hashlib.sha1(f"{int(is_button)}:{body}".encode("utf-8")).hexdigest()[:10]
        return f"cws-s-{digest}", body

    def _collect_css(self, node: ProjectedChain | ProjectedBlock, rules: dict[str, str]) -> None:
        is_btn = isinstance(node, ProjectedBlock) and node.kind == "button"
        cls, body = self._style_class_for(node.style, is_button=is_btn)
        if cls and body:
            rules[cls] = body
        if isinstance(node, ProjectedChain):
            for child in node.children:
                self._collect_css(child, rules)

    def _can_reuse_record(self, rec: _WidgetRecord, node: ProjectedChain | ProjectedBlock) -> bool:
        if rec.node_key != node.node_key:
            return False
        if isinstance(node, ProjectedChain):
            expected = "chain_scroll" if node.scroll else "chain"
            return rec.kind == expected
        return rec.kind == f"block_{node.kind}"

    def _apply_common_widget_props(
        self,
        widget: Gtk.Widget,
        style: StyleSpec,
        style_cls: str | None,
        old_cls: str | None,
        *,
        is_block: bool = False,
    ) -> None:
        if old_cls and old_cls != style_cls:
            widget.remove_css_class(old_cls)
        if style_cls and style_cls != old_cls:
            widget.add_css_class(style_cls)
        align_val = _gtk_align(style.align)
        if is_block and style.expand:
            widget.set_halign(Gtk.Align.FILL)
            widget.set_valign(align_val)
        else:
            widget.set_halign(align_val)
            widget.set_valign(align_val)
        if style.width is not None:
            widget.set_size_request(int(style.width), int(style.height or -1))
        elif style.height is not None:
            widget.set_size_request(-1, int(style.height))
        else:
            widget.set_size_request(-1, -1)

    def _create_record(self, node: ProjectedChain | ProjectedBlock) -> _WidgetRecord:
        if isinstance(node, ProjectedChain):
            orient = (
                Gtk.Orientation.HORIZONTAL
                if node.direction.lower() == "horizontal"
                else Gtk.Orientation.VERTICAL
            )
            box = Gtk.Box(orientation=orient, spacing=int(node.style.gap))
            if node.scroll:
                outer: Gtk.Widget = Gtk.ScrolledWindow()
                outer.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
                outer.set_vexpand(True)
                outer.set_hexpand(True)
                outer.set_child(box)
                kind = "chain_scroll"
            else:
                outer = box
                kind = "chain"
            rec = _WidgetRecord(
                node_key=node.node_key,
                kind=kind,
                outer_widget=outer,
                primary_widget=box,
            )
            self._update_record(rec, node)
            return rec

        kind = node.kind
        if kind == "button":
            w: Gtk.Widget = Gtk.Button(label=node.text)
            w._civil_node = node  # type: ignore[attr-defined]
            w.connect("clicked", self._on_button_clicked)
        elif kind == "checkbox":
            w = Gtk.CheckButton()
            w._civil_node = node  # type: ignore[attr-defined]
            w.connect("toggled", self._on_checkbox_toggled)
        elif kind == "input":
            w = Gtk.Entry()
            w._civil_node = node  # type: ignore[attr-defined]
            w.connect("changed", self._on_entry_changed)
            w.connect("activate", self._on_entry_activate)
        elif kind == "number":
            w = Gtk.SpinButton.new_with_range(node.min_value, node.max_value, node.step)
            w.set_digits(0 if node.step >= 1.0 else 2)
            w._civil_node = node  # type: ignore[attr-defined]
            w.connect("value-changed", self._on_spin_changed)
        elif kind == "canvas":
            w = Gtk.DrawingArea()
            w.set_content_width(min(node.logical_width, 640))
            w.set_content_height(min(node.logical_height, 440))
            w.set_draw_func(self._draw_canvas)
        elif kind == "spacer":
            w = Gtk.Box()
        else:
            w = Gtk.Label()
            w.set_wrap(True)
            w.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            w.set_selectable(False)
            kind = "text"

        rec = _WidgetRecord(
            node_key=node.node_key,
            kind=f"block_{kind}",
            outer_widget=w,
            primary_widget=w,
        )
        self._update_record(rec, node)
        return rec

    def _update_record(self, rec: _WidgetRecord, node: ProjectedChain | ProjectedBlock) -> None:
        is_btn = isinstance(node, ProjectedBlock) and node.kind == "button"
        cls, _ = self._style_class_for(node.style, is_button=is_btn)

        if isinstance(node, ProjectedChain):
            box = rec.primary_widget
            assert isinstance(box, Gtk.Box)
            orient = (
                Gtk.Orientation.HORIZONTAL
                if node.direction.lower() == "horizontal"
                else Gtk.Orientation.VERTICAL
            )
            box.set_orientation(orient)
            box.set_spacing(int(node.style.gap))
            rec.outer_widget.set_hexpand(bool(node.style.expand))
            rec.outer_widget.set_vexpand(bool(node.style.expand) or node.scroll)
            self._apply_common_widget_props(rec.outer_widget, node.style, cls, rec.style_class)
            rec.style_class = cls

            can_reuse_all = len(rec.children) == len(node.children) and all(
                self._can_reuse_record(old_c, new_c)
                for old_c, new_c in zip(rec.children, node.children)
            )
            if can_reuse_all:
                for old_c, new_c in zip(rec.children, node.children):
                    self._update_record(old_c, new_c)
            else:
                child_w = box.get_first_child()
                while child_w is not None:
                    nxt = child_w.get_next_sibling()
                    box.remove(child_w)
                    child_w = nxt
                rec.children = []
                for c_node in node.children:
                    c_rec = self._create_record(c_node)
                    rec.children.append(c_rec)
                    box.append(c_rec.outer_widget)
            return

        w = rec.primary_widget
        w._civil_node = node  # type: ignore[attr-defined]
        self._apply_common_widget_props(w, node.style, cls, rec.style_class, is_block=True)
        rec.style_class = cls

        if node.kind == "button":
            assert isinstance(w, Gtk.Button)
            w.set_label(node.text)
            w.set_hexpand(bool(node.style.expand))
        elif node.kind == "checkbox":
            assert isinstance(w, Gtk.CheckButton)
            w.set_active(bool(node.value))
            if node.text:
                w.set_label(node.text)
        elif node.kind == "input":
            assert isinstance(w, Gtk.Entry)
            w.set_hexpand(bool(node.style.expand))
            w.set_placeholder_text(node.placeholder)
            txt = str(node.value or "")
            if w.get_text() != txt:
                w.set_text(txt)
        elif node.kind == "number":
            assert isinstance(w, Gtk.SpinButton)
            w.set_range(node.min_value, node.max_value)
            val = float(node.value or 0.0)
            if abs(w.get_value() - val) > 1e-6:
                w.set_value(val)
        elif node.kind == "canvas":
            assert isinstance(w, Gtk.DrawingArea)
            w.set_hexpand(bool(node.style.expand))
            w.set_vexpand(bool(node.style.expand))
            w._civil_commands = node.commands  # type: ignore[attr-defined]
            w._civil_logical_w = node.logical_width  # type: ignore[attr-defined]
            w._civil_logical_h = node.logical_height  # type: ignore[attr-defined]
            w._civil_bg = node.style.bg  # type: ignore[attr-defined]
            w.queue_draw()
        elif node.kind == "spacer":
            w.set_hexpand(True)
            w.set_vexpand(False)
        else:
            assert isinstance(w, Gtk.Label)
            w.set_text(node.text)
            w.set_hexpand(bool(node.style.expand))
            w.set_justify(_gtk_justify(node.style.text_align))
            if node.style.text_align == "center":
                w.set_xalign(0.5)
            elif node.style.text_align == "right":
                w.set_xalign(1.0)
            else:
                w.set_xalign(0.0)

    def _draw_canvas(self, area: Gtk.DrawingArea, cr: Any, width: int, height: int) -> None:
        cmds = getattr(area, "_civil_commands", [])
        lw = getattr(area, "_civil_logical_w", 660)
        lh = getattr(area, "_civil_logical_h", 480)
        bg = getattr(area, "_civil_bg", None)
        _render_draw_commands(cr, width, height, cmds, lw, lh, fallback_bg=bg)

    def _on_button_clicked(self, btn: Gtk.Button) -> None:
        if self._syncing_widgets or self.engine is None:
            return
        node: ProjectedBlock | None = getattr(btn, "_civil_node", None)
        if node and node.action:
            self.engine.dispatch_action(node.action, node.action_args, node.ctx)
            self.render_ui()
            self._ensure_debounce_timer()

    def _on_checkbox_toggled(self, chk: Gtk.CheckButton) -> None:
        if self._syncing_widgets or self.engine is None:
            return
        node: ProjectedBlock | None = getattr(chk, "_civil_node", None)
        if not node:
            return
        if node.bind:
            self.engine.set_bound_value(node.bind, chk.get_active(), node.ctx)
        if node.action:
            self.engine.dispatch_action(node.action, node.action_args, node.ctx)
        self.render_ui()
        self._ensure_debounce_timer()

    def _on_entry_changed(self, entry: Gtk.Entry) -> None:
        if self._syncing_widgets or self.engine is None:
            return
        node: ProjectedBlock | None = getattr(entry, "_civil_node", None)
        if node and node.bind:
            self.engine.set_bound_value(node.bind, entry.get_text(), node.ctx, debounce_ms=100)
            self._ensure_debounce_timer()

    def _on_entry_activate(self, entry: Gtk.Entry) -> None:
        if self._syncing_widgets or self.engine is None:
            return
        node: ProjectedBlock | None = getattr(entry, "_civil_node", None)
        if not node:
            return
        if node.bind:
            self.engine.set_bound_value(node.bind, entry.get_text(), node.ctx, debounce_ms=0)
        if node.on_submit:
            self.engine.dispatch_action(node.on_submit, node.action_args, node.ctx)
            self.render_ui()
            self._ensure_debounce_timer()

    def _on_spin_changed(self, spin: Gtk.SpinButton) -> None:
        if self._syncing_widgets or self.engine is None:
            return
        node: ProjectedBlock | None = getattr(spin, "_civil_node", None)
        if node and node.bind:
            val: Any = int(round(spin.get_value())) if node.step >= 1.0 else spin.get_value()
            self.engine.set_bound_value(node.bind, val, node.ctx)
            self.render_ui()
            self._ensure_debounce_timer()


def _format_bytes_human(num_bytes: int) -> str:
    val = float(num_bytes)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if val < 1024.0 or unit == "GiB":
            return f"{int(val)} {unit}" if unit == "B" else f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{num_bytes} B"


class PackConfirmWindow(Adw.ApplicationWindow):
    """Confirmation dialog for packing a Civil folder into a binary ZIP `.cwapp` bundle."""

    def __init__(
        self,
        app: Adw.Application,
        target_path: str,
        *,
        workspaces_root: str | None = None,
    ) -> None:
        super().__init__(application=app, title="Confirm Pack")
        self.target_path = os.path.abspath(os.path.expanduser(target_path))
        self.workspaces_root = workspaces_root
        self.set_default_size(500, 360)
        self.set_resizable(False)

        self.toast_overlay = Adw.ToastOverlay()
        self.set_content(self.toast_overlay)

        tv = Adw.ToolbarView()
        self.toast_overlay.set_child(tv)

        info = summarize_folder_for_pack(self.target_path, workspaces_root=workspaces_root)
        hb = Adw.HeaderBar()
        hb.set_title_widget(Adw.WindowTitle(title="Confirm Pack", subtitle=info["folder_name"]))
        tv.add_top_bar(hb)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(460)
        clamp.set_margin_top(16)
        clamp.set_margin_bottom(16)
        clamp.set_margin_start(16)
        clamp.set_margin_end(16)
        tv.set_content(clamp)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        clamp.set_child(box)

        grp = Adw.PreferencesGroup()
        grp.set_title(f'Pack "{info["folder_name"]}" into a .cwapp Bundle')
        grp.set_description(
            "Creates a self-contained binary ZIP .cwapp file that auto-unpacks to run and syncs changes back."
        )

        src_row = Adw.ActionRow(
            title="Source Folder",
            subtitle=f'{info["folder_path"]} ({info["file_count"]} files · {_format_bytes_human(int(info["total_bytes"]))})',
        )
        src_row.set_use_markup(False)
        grp.add(src_row)

        dst_note = "Updates existing .cwapp bundle" if info["cwapp_exists"] else "Creates new binary ZIP .cwapp bundle"
        dst_row = Adw.ActionRow(
            title="Output Bundle",
            subtitle=f'{info["cwapp_path"]} ({dst_note})',
        )
        dst_row.set_use_markup(False)
        grp.add(dst_row)

        self.delete_check = Gtk.CheckButton()
        self.delete_check.set_active(False)
        self.delete_check.set_valign(Gtk.Align.CENTER)
        del_row = Adw.ActionRow(
            title=f'Delete external folder "{info["folder_name"]}" after packing',
            subtitle="Leave unchecked to keep the folder on disk, or check to keep only the packed .cwapp bundle.",
        )
        del_row.set_use_markup(False)
        del_row.add_prefix(self.delete_check)
        del_row.set_activatable_widget(self.delete_check)
        grp.add(del_row)
        box.append(grp)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        btn_row.set_halign(Gtk.Align.END)

        cancel_btn = Gtk.Button(label="Cancel")
        cancel_btn.connect("clicked", lambda *_: self.close())
        btn_row.append(cancel_btn)

        pack_btn = Gtk.Button(label="Pack .cwapp")
        pack_btn.add_css_class("suggested-action")
        pack_btn.connect("clicked", self._on_confirm)
        btn_row.append(pack_btn)
        box.append(btn_row)

    def _on_confirm(self, _btn: Gtk.Button) -> None:
        try:
            pack_folder_as_cwapp(
                self.target_path,
                delete_folder=self.delete_check.get_active(),
                workspaces_root=self.workspaces_root,
            )
            self.close()
        except Exception as exc:
            self.toast_overlay.add_toast(Adw.Toast.new(f"Pack failed: {exc}"))


class UnpackConfirmWindow(Adw.ApplicationWindow):
    """Confirmation dialog when unpacking a `.cwapp` bundle over an existing sibling folder."""

    def __init__(
        self,
        app: Adw.Application,
        cwapp_path: str,
        *,
        workspaces_root: str | None = None,
    ) -> None:
        super().__init__(application=app, title="Confirm Unpack")
        self.cwapp_path = os.path.abspath(os.path.expanduser(cwapp_path))
        self.workspaces_root = workspaces_root
        self.set_default_size(480, 260)
        self.set_resizable(False)

        self.toast_overlay = Adw.ToastOverlay()
        self.set_content(self.toast_overlay)

        tv = Adw.ToolbarView()
        self.toast_overlay.set_child(tv)

        stem = clean_app_stem(os.path.basename(self.cwapp_path))
        hb = Adw.HeaderBar()
        hb.set_title_widget(Adw.WindowTitle(title="Confirm Unpack", subtitle=os.path.basename(self.cwapp_path)))
        tv.add_top_bar(hb)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(440)
        clamp.set_margin_top(16)
        clamp.set_margin_bottom(16)
        clamp.set_margin_start(16)
        clamp.set_margin_end(16)
        tv.set_content(clamp)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        clamp.set_child(box)

        grp = Adw.PreferencesGroup()
        grp.set_title(f'Replace existing "{stem}/" folder?')
        grp.set_description(
            f'A folder named "{stem}" already exists beside "{os.path.basename(self.cwapp_path)}". '
            f'Replacing it will extract the packed bundle into "{stem}/" and switch '
            f'"{os.path.basename(self.cwapp_path)}" back to unpacked side-by-side mode.'
        )
        box.append(grp)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        btn_row.set_halign(Gtk.Align.END)

        cancel_btn = Gtk.Button(label="Cancel")
        cancel_btn.connect("clicked", lambda *_: self.close())
        btn_row.append(cancel_btn)

        unpack_btn = Gtk.Button(label="Replace & Unpack")
        unpack_btn.add_css_class("destructive-action")
        unpack_btn.connect("clicked", self._on_confirm)
        btn_row.append(unpack_btn)
        box.append(btn_row)

    def _on_confirm(self, _btn: Gtk.Button) -> None:
        try:
            unpack_cwapp_to_folder(
                self.cwapp_path,
                overwrite=True,
                workspaces_root=self.workspaces_root,
            )
            self.close()
        except Exception as exc:
            self.toast_overlay.add_toast(Adw.Toast.new(f"Unpack failed: {exc}"))


class CivilLauncherApp(Adw.Application):
    """GTK4/Libadwaita application container supporting Home launcher and independent instances."""

    def __init__(
        self,
        app_dir: str | None = None,
        *,
        requested_session: str | None = None,
        new_session: bool = False,
        workspaces_root: str | None = None,
        dialog_mode: str | None = None,
    ) -> None:
        super().__init__(
            application_id="in.tagme.civil.launcher",
            flags=Gio.ApplicationFlags.NON_UNIQUE,
        )
        self.app_dir = app_dir
        self.requested_session = requested_session
        self.new_session = new_session
        self.workspaces_root = workspaces_root
        self.dialog_mode = dialog_mode
        self._engine: LauncherEngine | None = None

    def do_activate(self) -> None:
        if self.dialog_mode == "pack" and self.app_dir is not None:
            PackConfirmWindow(self, self.app_dir, workspaces_root=self.workspaces_root).present()
            return
        if self.dialog_mode == "unpack" and self.app_dir is not None:
            UnpackConfirmWindow(self, self.app_dir, workspaces_root=self.workspaces_root).present()
            return
        launch_target, needs_picker, _cfg, _sessions = resolve_launch_plan(
            self.app_dir,
            requested_session=self.requested_session,
            new_session=self.new_session,
            workspaces_root=self.workspaces_root,
        )
        if launch_target is not None and not needs_picker and self._engine is None:
            self._engine = LauncherEngine(
                launch_target,
                requested_session=self.requested_session,
                new_session=self.new_session,
                workspaces_root=self.workspaces_root,
            )
        win = LauncherWindow(
            self,
            self._engine,
            workspaces_root=self.workspaces_root,
            initial_session_target=launch_target if needs_picker else None,
        )
        win.present()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="civil-launcher",
        description="Launch Civil Launcher Home or run a Civil Workspace folder as a GTK4 application",
    )
    parser.add_argument(
        "folder",
        nargs="?",
        default=None,
        help="Optional path to Civil application folder or .cwapp file (omit to open Civil Launcher Home)",
    )
    parser.add_argument("--session", default=None, help="Attach to a specific session folder name")
    parser.add_argument(
        "--new-session",
        action="store_true",
        help="Force creating a brand-new isolated session folder",
    )
    parser.add_argument(
        "--confirm-pack",
        action="store_true",
        help="Open Confirm Pack modal for a Civil folder or .cwapp stub",
    )
    parser.add_argument(
        "--confirm-unpack",
        action="store_true",
        help="Unpack a packed .cwapp bundle (prompting if destination folder exists)",
    )
    parser.add_argument("--root", default=None, help="Override ~/Workspaces root directory")
    args = parser.parse_args(argv)

    if args.confirm_pack:
        if args.folder is None:
            print("Error: --confirm-pack requires a folder or .cwapp path", file=sys.stderr)
            return 1
        try:
            summarize_folder_for_pack(args.folder, workspaces_root=args.root)
        except (FileNotFoundError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        app = CivilLauncherApp(
            os.path.abspath(os.path.expanduser(args.folder)),
            workspaces_root=args.root,
            dialog_mode="pack",
        )
        return app.run([])

    if args.confirm_unpack:
        if args.folder is None:
            print("Error: --confirm-unpack requires a .cwapp file path", file=sys.stderr)
            return 1
        cwapp_abs = os.path.abspath(os.path.expanduser(args.folder))
        if not os.path.isfile(cwapp_abs):
            print(f"Error: .cwapp file not found: {cwapp_abs}", file=sys.stderr)
            return 1
        parent = os.path.dirname(cwapp_abs)
        stem = clean_app_stem(os.path.basename(cwapp_abs))
        dest_dir = os.path.join(parent, stem)
        if not is_packed_cwapp(cwapp_abs) or not os.path.exists(dest_dir):
            try:
                unpack_cwapp_to_folder(cwapp_abs, overwrite=False, workspaces_root=args.root)
            except (FileNotFoundError, FileExistsError, ValueError) as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 1
            return 0
        app = CivilLauncherApp(
            cwapp_abs,
            workspaces_root=args.root,
            dialog_mode="unpack",
        )
        return app.run([])

    target: str | None = None
    if args.folder is not None:
        try:
            target, _needs_picker, _cfg, _sessions = resolve_launch_plan(
                args.folder,
                requested_session=args.session,
                new_session=args.new_session,
                workspaces_root=args.root,
            )
        except (FileNotFoundError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

    app = CivilLauncherApp(
        target,
        requested_session=args.session,
        new_session=args.new_session,
        workspaces_root=args.root,
    )
    return app.run([])


if __name__ == "__main__":
    raise SystemExit(main())
