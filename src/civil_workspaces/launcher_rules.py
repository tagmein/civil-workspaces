"""Pure-data declarative rules, expressions, actions, and projections for Civil Launcher."""

from __future__ import annotations

import datetime as dt
import os
import re
import shutil
from typing import Any

from .launcher_model import RenderContext, StateTree, format_civil_text

_ITEM_NUM_RE = re.compile(r"^(.+)_(\d+)$")


def load_rules(app_dir: str, state: StateTree) -> dict[str, Any]:
    """Load `rules.dict` and/or `Rules/*.dict` from a Civil app folder."""
    merged: dict[str, Any] = {
        "defaults": {},
        "session_defaults": {},
        "key_bindings": {},
        "actions": {},
        "projections": [],
    }
    candidates: list[str] = []
    root_rules = os.path.join(app_dir, "rules.dict")
    if os.path.isfile(root_rules):
        candidates.append(root_rules)
    rules_dir = os.path.join(app_dir, "Rules")
    if os.path.isdir(rules_dir):
        for fname in sorted(os.listdir(rules_dir)):
            if fname.endswith(".dict") or fname.endswith(".record"):
                candidates.append(os.path.join(rules_dir, fname))

    for path in candidates:
        data = state.read_file_value(path, default={})
        if not isinstance(data, dict):
            continue
        for dict_key in ("defaults", "session_defaults", "key_bindings", "actions"):
            if isinstance(data.get(dict_key), dict):
                merged[dict_key].update(data[dict_key])
        if isinstance(data.get("projections"), list):
            merged["projections"].extend(data["projections"])
        if isinstance(data.get("on_init"), str):
            merged["on_init"] = data["on_init"]
    return merged


def _eval_grid_scene(spec: dict[str, Any], state: StateTree, ctx: RenderContext) -> list[dict[str, Any]]:
    """Evaluate a pure-data $grid_scene operator into a canonical draw.list command array."""
    logical_w = float(eval_expr(spec.get("logical_width", 660), state, ctx))
    logical_h = float(eval_expr(spec.get("logical_height", 460), state, ctx))
    pad = float(eval_expr(spec.get("padding", 18), state, ctx))
    grid_rows = eval_expr(spec.get("grid"), state, ctx)
    tile_styles = spec.get("tile_styles") or {}

    commands: list[dict[str, Any]] = []
    bg = eval_expr(spec.get("bg"), state, ctx)
    if bg:
        commands.append({"op": "clear", "color": str(bg)})

    if not isinstance(grid_rows, list) or not grid_rows:
        return commands

    rows = [str(r) for r in grid_rows]
    row_count = len(rows)
    col_count = max((len(r) for r in rows), default=0)
    if row_count == 0 or col_count == 0:
        return commands

    avail_w = max(1.0, logical_w - 2.0 * pad)
    avail_h = max(1.0, logical_h - 2.0 * pad)
    tile = min(avail_w / col_count, avail_h / row_count)
    ox = (logical_w - col_count * tile) / 2.0
    oy = (logical_h - row_count * tile) / 2.0

    # 1. Static grid tiles
    for gy, row_str in enumerate(rows):
        for gx, ch in enumerate(row_str):
            style = tile_styles.get(ch)
            if not isinstance(style, dict):
                continue
            inset = float(style.get("inset", 0.0)) * tile
            tx = ox + gx * tile + inset
            ty = oy + gy * tile + inset
            tw = max(1.0, tile - 2.0 * inset)
            th = max(1.0, tile - 2.0 * inset)
            cmd: dict[str, Any] = {
                "op": "rect",
                "x": round(tx, 2),
                "y": round(ty, 2),
                "w": round(tw, 2),
                "h": round(th, 2),
            }
            if style.get("fill"):
                cmd["fill"] = str(style["fill"])
            if style.get("stroke"):
                cmd["stroke"] = str(style["stroke"])
                cmd["stroke_width"] = float(style.get("stroke_width", 1.0))
            if style.get("radius_ratio"):
                cmd["radius"] = round(float(style["radius_ratio"]) * min(tw, th), 2)
            elif style.get("radius"):
                cmd["radius"] = float(style["radius"])
            commands.append(cmd)

    # 2. Coordinate markers (e.g. collectibles, exit portal)
    for marker in spec.get("markers") or []:
        if not isinstance(marker, dict):
            continue
        if "when" in marker and not bool(eval_expr(marker["when"], state, ctx)):
            continue
        excluded: set[tuple[int, int]] = set()
        if "exclude" in marker:
            exc_list = eval_expr(marker["exclude"], state, ctx)
            if isinstance(exc_list, list):
                for pt in exc_list:
                    if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                        excluded.add((int(pt[0]), int(pt[1])))

        coords: list[tuple[int, int]] = []
        if "coord" in marker:
            pt = eval_expr(marker["coord"], state, ctx)
            if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                coords.append((int(pt[0]), int(pt[1])))
        if "coords" in marker:
            pts = eval_expr(marker["coords"], state, ctx)
            if isinstance(pts, list):
                for pt in pts:
                    if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                        coords.append((int(pt[0]), int(pt[1])))

        shapes = marker.get("shapes") or []
        for gx, gy in coords:
            if (gx, gy) in excluded:
                continue
            _emit_tile_shapes(commands, shapes, ox + gx * tile, oy + gy * tile, tile, state, ctx)

    # 3. Dynamic entities (e.g. player character)
    for entity in spec.get("entities") or []:
        if not isinstance(entity, dict):
            continue
        if "when" in entity and not bool(eval_expr(entity["when"], state, ctx)):
            continue
        ex = eval_expr(entity.get("x"), state, ctx)
        ey = eval_expr(entity.get("y"), state, ctx)
        if ex is None or ey is None:
            continue
        _emit_tile_shapes(
            commands,
            entity.get("shapes") or [],
            ox + float(ex) * tile,
            oy + float(ey) * tile,
            tile,
            state,
            ctx,
        )

    return commands


def _emit_tile_shapes(
    commands: list[dict[str, Any]],
    shapes: list[dict[str, Any]],
    cell_x: float,
    cell_y: float,
    tile: float,
    state: StateTree,
    ctx: RenderContext,
) -> None:
    """Convert normalized (0..1) tile-relative shapes into pixel-space draw.list records."""
    for shape in shapes:
        if not isinstance(shape, dict):
            continue
        if "when" in shape and not bool(eval_expr(shape["when"], state, ctx)):
            continue
        stype = str(shape.get("type", "rect"))
        cmd: dict[str, Any] = {"op": stype}

        if stype == "rect":
            cmd["x"] = round(cell_x + float(shape.get("x", 0.0)) * tile, 2)
            cmd["y"] = round(cell_y + float(shape.get("y", 0.0)) * tile, 2)
            cmd["w"] = round(float(shape.get("w", 1.0)) * tile, 2)
            cmd["h"] = round(float(shape.get("h", 1.0)) * tile, 2)
            if "radius" in shape:
                cmd["radius"] = round(float(shape["radius"]) * tile, 2)
        elif stype == "circle":
            cmd["cx"] = round(cell_x + float(shape.get("cx", 0.5)) * tile, 2)
            cmd["cy"] = round(cell_y + float(shape.get("cy", 0.5)) * tile, 2)
            cmd["r"] = round(float(shape.get("r", 0.35)) * tile, 2)
        elif stype == "ellipse":
            cmd["cx"] = round(cell_x + float(shape.get("cx", 0.5)) * tile, 2)
            cmd["cy"] = round(cell_y + float(shape.get("cy", 0.5)) * tile, 2)
            cmd["rx"] = round(float(shape.get("rx", 0.35)) * tile, 2)
            cmd["ry"] = round(float(shape.get("ry", 0.25)) * tile, 2)
        elif stype == "line":
            cmd["x1"] = round(cell_x + float(shape.get("x1", 0.0)) * tile, 2)
            cmd["y1"] = round(cell_y + float(shape.get("y1", 0.0)) * tile, 2)
            cmd["x2"] = round(cell_x + float(shape.get("x2", 1.0)) * tile, 2)
            cmd["y2"] = round(cell_y + float(shape.get("y2", 1.0)) * tile, 2)
        elif stype == "polygon":
            pts = shape.get("points") or []
            cmd["points"] = [
                [round(cell_x + float(px) * tile, 2), round(cell_y + float(py) * tile, 2)]
                for px, py in pts
            ]
        elif stype == "text":
            cmd["x"] = round(cell_x + float(shape.get("x", 0.5)) * tile, 2)
            cmd["y"] = round(cell_y + float(shape.get("y", 0.5)) * tile, 2)
            cmd["text"] = str(eval_expr(shape.get("text", ""), state, ctx))
            cmd["font_size"] = round(float(shape.get("font_size", 0.32)) * tile, 2)
            if shape.get("bold"):
                cmd["bold"] = True

        for key in ("fill", "stroke"):
            if key in shape and shape[key] is not None:
                cmd[key] = str(eval_expr(shape[key], state, ctx))
        if "stroke_width" in shape and shape["stroke_width"] is not None:
            cmd["stroke_width"] = round(max(1.0, float(shape["stroke_width"]) * tile), 2)

        commands.append(cmd)


def eval_expr(expr: Any, state: StateTree, ctx: RenderContext | None = None) -> Any:
    """Evaluate a pure Civil expression against StateTree and RenderContext."""
    active_ctx = ctx or state.default_context()

    if expr is None or isinstance(expr, (bool, int, float, str)):
        return expr

    if isinstance(expr, list):
        return [eval_expr(item, state, active_ctx) for item in expr]

    if not isinstance(expr, dict):
        return expr

    if len(expr) != 1 or not next(iter(expr.keys())).startswith("$"):
        return {k: eval_expr(v, state, active_ctx) for k, v in expr.items()}

    op, arg = next(iter(expr.items()))

    if op == "$get":
        if isinstance(arg, list) and len(arg) >= 2:
            path_val = eval_expr(arg[0], state, active_ctx)
            val = state.read_ref(str(path_val), active_ctx, default=None)
            return eval_expr(arg[1], state, active_ctx) if val is None else val
        path_val = eval_expr(arg, state, active_ctx)
        return state.read_ref(str(path_val), active_ctx, default=None)

    if op == "$var":
        if isinstance(arg, list) and len(arg) >= 2:
            name = str(eval_expr(arg[0], state, active_ctx))
            if name in active_ctx.local_vars:
                return active_ctx.local_vars[name]
            return eval_expr(arg[1], state, active_ctx)
        return active_ctx.local_vars.get(str(arg))

    if op == "$template":
        tmpl = str(eval_expr(arg, state, active_ctx))
        return state.interpolate_text(tmpl, active_ctx)

    if op == "$add":
        vals = [eval_expr(a, state, active_ctx) for a in arg]
        total: Any = 0
        for v in vals:
            if v is not None:
                total = total + v
        return total

    if op == "$sub":
        vals = [eval_expr(a, state, active_ctx) for a in arg]
        if not vals:
            return 0
        if len(vals) == 1:
            return -(vals[0] or 0)
        res = vals[0] if vals[0] is not None else 0
        for v in vals[1:]:
            if v is not None:
                res = res - v
        return res

    if op == "$mul":
        vals = [eval_expr(a, state, active_ctx) for a in arg]
        res: Any = 1
        for v in vals:
            res = res * (0 if v is None else v)
        return res

    if op == "$min":
        vals = [v for v in (eval_expr(a, state, active_ctx) for a in arg) if v is not None]
        return min(vals) if vals else 0

    if op == "$max":
        vals = [v for v in (eval_expr(a, state, active_ctx) for a in arg) if v is not None]
        return max(vals) if vals else 0

    if op == "$clamp":
        val, lo, hi = [eval_expr(a, state, active_ctx) for a in arg[:3]]
        return max(lo, min(hi, val))

    if op == "$eq":
        return eval_expr(arg[0], state, active_ctx) == eval_expr(arg[1], state, active_ctx)

    if op == "$ne":
        return eval_expr(arg[0], state, active_ctx) != eval_expr(arg[1], state, active_ctx)

    if op == "$lt":
        a, b = eval_expr(arg[0], state, active_ctx), eval_expr(arg[1], state, active_ctx)
        return False if (a is None or b is None) else a < b

    if op == "$lte":
        a, b = eval_expr(arg[0], state, active_ctx), eval_expr(arg[1], state, active_ctx)
        return False if (a is None or b is None) else a <= b

    if op == "$gt":
        a, b = eval_expr(arg[0], state, active_ctx), eval_expr(arg[1], state, active_ctx)
        return False if (a is None or b is None) else a > b

    if op == "$gte":
        a, b = eval_expr(arg[0], state, active_ctx), eval_expr(arg[1], state, active_ctx)
        return False if (a is None or b is None) else a >= b

    if op == "$and":
        return all(bool(eval_expr(a, state, active_ctx)) for a in arg)

    if op == "$or":
        return any(bool(eval_expr(a, state, active_ctx)) for a in arg)

    if op == "$not":
        return not bool(eval_expr(arg, state, active_ctx))

    if op == "$if":
        cond = eval_expr(arg[0], state, active_ctx)
        branch = arg[1] if cond else (arg[2] if len(arg) > 2 else None)
        return eval_expr(branch, state, active_ctx)

    if op == "$len":
        val = eval_expr(arg, state, active_ctx)
        return 0 if val is None else len(val)

    if op == "$in":
        needle = eval_expr(arg[0], state, active_ctx)
        haystack = eval_expr(arg[1], state, active_ctx)
        return False if haystack is None else (needle in haystack)

    if op == "$index":
        container = eval_expr(arg[0], state, active_ctx)
        key = eval_expr(arg[1], state, active_ctx)
        default = eval_expr(arg[2], state, active_ctx) if len(arg) > 2 else None
        if isinstance(container, dict):
            return container.get(str(key), container.get(key, default))
        if isinstance(container, list) and isinstance(key, int):
            if 0 <= key < len(container):
                return container[key]
        return default

    if op == "$grid_at":
        grid = eval_expr(arg[0], state, active_ctx)
        gx = int(eval_expr(arg[1], state, active_ctx))
        gy = int(eval_expr(arg[2], state, active_ctx))
        if isinstance(grid, list) and 0 <= gy < len(grid):
            row = grid[gy]
            if isinstance(row, (str, list)) and 0 <= gx < len(row):
                return row[gx]
        return None

    if op == "$concat":
        vals = [eval_expr(a, state, active_ctx) for a in arg]
        if vals and all(isinstance(v, list) for v in vals):
            out: list[Any] = []
            for v in vals:
                out.extend(v)
            return out
        return "".join(format_civil_text(v) for v in vals)

    if op == "$trim":
        val = eval_expr(arg, state, active_ctx)
        return "" if val is None else format_civil_text(val).strip()

    if op == "$coalesce":
        for sub in arg:
            val = eval_expr(sub, state, active_ctx)
            if val is not None:
                return val
        return None

    if op == "$today":
        return dt.date.today().isoformat()

    if op == "$abs":
        val = eval_expr(arg, state, active_ctx)
        return 0 if val is None else abs(val)

    if op == "$to_int":
        val = eval_expr(arg, state, active_ctx)
        return 0 if val is None else int(val)

    if op == "$count_items":
        parent = str(eval_expr(arg["parent"], state, active_ctx))
        items = state.list_items(parent, active_ctx)
        where = arg.get("where")
        if where is None:
            return len(items)
        count = 0
        for item_val, item_name, idx in items:
            item_ctx = active_ctx.with_item(item_val, item_name, idx)
            if eval_expr(where, state, item_ctx):
                count += 1
        return count

    if op == "$grid_scene":
        return _eval_grid_scene(arg, state, active_ctx)

    raise ValueError(f"Unsupported rule expression operator: {op!r}")


def _next_item_folder_path(parent_dir: str, prefix: str) -> str:
    os.makedirs(parent_dir, exist_ok=True)
    max_num = 0
    for entry in os.listdir(parent_dir):
        m = _ITEM_NUM_RE.match(entry)
        if m and m.group(1) == prefix:
            max_num = max(max_num, int(m.group(2)))
    return os.path.join(parent_dir, f"{prefix}_{max_num + 1:03d}")


def _run_steps(
    steps: list[dict[str, Any]],
    rules: dict[str, Any],
    state: StateTree,
    ctx: RenderContext,
    depth: int = 0,
) -> None:
    if depth > 24:
        raise RuntimeError("Rule action execution exceeded max recursion depth")
    for step in steps:
        if not isinstance(step, dict):
            continue
        op = step.get("op")
        if op == "set":
            val = eval_expr(step["value"], state, ctx)
            deb = int(step.get("debounce_ms", 0))
            state.write_value(str(step["path"]), val, ctx, debounce_ms=deb)
        elif op == "toggle":
            path_expr = str(step["path"])
            cur = bool(state.read_ref(path_expr, ctx, default=False))
            state.write_value(path_expr, not cur, ctx)
        elif op == "let":
            cur_ctx = ctx
            raw_vars = step.get("vars") or {}
            if isinstance(raw_vars, list):
                pairs = [
                    (str(item["name"]), item["value"])
                    for item in raw_vars
                    if isinstance(item, dict) and "name" in item and "value" in item
                ]
            else:
                pairs = [(str(k), v) for k, v in raw_vars.items()]
            for var_name, val_expr in pairs:
                computed = eval_expr(val_expr, state, cur_ctx)
                cur_ctx = cur_ctx.with_vars({var_name: computed})
            _run_steps(step.get("do") or [], rules, state, cur_ctx, depth + 1)
        elif op == "if":
            cond = bool(eval_expr(step["cond"], state, ctx))
            branch = step.get("then") if cond else step.get("else")
            if branch:
                _run_steps(branch, rules, state, ctx, depth + 1)
        elif op == "list_append_unique":
            path_expr = str(step["path"])
            val = eval_expr(step["value"], state, ctx)
            cur = state.read_ref(path_expr, ctx, default=[])
            lst = list(cur) if isinstance(cur, list) else []
            if val not in lst:
                lst.append(val)
                state.write_value(path_expr, lst, ctx)
        elif op == "list_remove":
            path_expr = str(step["path"])
            val = eval_expr(step["value"], state, ctx)
            cur = state.read_ref(path_expr, ctx, default=[])
            if isinstance(cur, list):
                state.write_value(path_expr, [x for x in cur if x != val], ctx)
        elif op == "create_item_folder":
            parent_dir = state.resolve_fs_path(str(step["parent"]), ctx)
            prefix = str(step.get("prefix", "item"))
            item_dir = _next_item_folder_path(parent_dir, prefix)
            os.makedirs(item_dir, exist_ok=True)
            for fname, val_expr in (step.get("files") or {}).items():
                val = eval_expr(val_expr, state, ctx)
                state.write_value(os.path.join(item_dir, str(fname)), val, ctx)
            state.invalidate_path(parent_dir)
        elif op == "delete_path":
            target = state.resolve_fs_path(str(step["path"]), ctx)
            if target in (state.app_dir, state.session_dir):
                raise ValueError("Refusing to delete app or session root directory")
            if os.path.isdir(target):
                shutil.rmtree(target)
                state.invalidate_path(target)
            elif os.path.isfile(target):
                os.unlink(target)
                state.invalidate_path(target)
        elif op == "delete_where":
            parent_expr = str(step["parent"])
            where_expr = step["where"]
            for item_val, item_name, idx in state.list_items(parent_expr, ctx):
                item_ctx = ctx.with_item(item_val, item_name, idx)
                if eval_expr(where_expr, state, item_ctx) and isinstance(item_val, str):
                    target = state._confine_path(item_val)
                    if target not in (state.app_dir, state.session_dir) and os.path.isdir(target):
                        shutil.rmtree(target)
                        state.invalidate_path(target)
        elif op == "call":
            target_action = str(step["action"])
            sub_steps = (rules.get("actions") or {}).get(target_action)
            if isinstance(sub_steps, list):
                sub_args = {
                    k: eval_expr(v, state, ctx)
                    for k, v in (step.get("args") or {}).items()
                }
                _run_steps(sub_steps, rules, state, ctx.with_vars(sub_args), depth + 1)
        else:
            raise ValueError(f"Unsupported rule step op: {op!r}")


def execute_action(
    action_name: str,
    args: dict[str, Any] | None,
    rules: dict[str, Any],
    state: StateTree,
    ctx: RenderContext | None = None,
) -> bool:
    """Execute a named declarative action from rules.dict and reproject derived files."""
    steps = (rules.get("actions") or {}).get(action_name)
    if not isinstance(steps, list):
        return False
    base_ctx = ctx or state.default_context()
    if args:
        base_ctx = base_ctx.with_vars(args)
    _run_steps(steps, rules, state, base_ctx)
    run_projections(rules, state)
    return True


def run_projections(rules: dict[str, Any], state: StateTree) -> None:
    """Recompute all declarative projections from current file state."""
    ctx = state.default_context()
    for proj in rules.get("projections") or []:
        if not isinstance(proj, dict):
            continue
        target = proj.get("target")
        if not target or "value" not in proj:
            continue
        val = eval_expr(proj["value"], state, ctx)
        deb = int(proj.get("debounce_ms", 0))
        state.write_value(str(target), val, ctx, debounce_ms=deb)


def ensure_defaults(rules: dict[str, Any], state: StateTree) -> None:
    """Initialize missing app and session defaults, run optional on_init, and project."""
    ctx = state.default_context()
    for section in ("defaults", "session_defaults"):
        raw_sec = rules.get(section)
        if not raw_sec:
            continue
        if isinstance(raw_sec, list):
            items = [
                (str(item["path"]), item["value"])
                for item in raw_sec
                if isinstance(item, dict) and "path" in item and "value" in item
            ]
        else:
            raw_items = [(str(k), v) for k, v in raw_sec.items()]
            # Non-templated paths first so templated paths like "$session/{$session/level_dir.str}/..."
            # resolve cleanly regardless of JSON key sorting.
            items = [it for it in raw_items if "{" not in it[0]] + [
                it for it in raw_items if "{" in it[0]
            ]
        for path_expr, val_expr in items:
            abs_p = state.resolve_fs_path(path_expr, ctx)
            if not os.path.isfile(abs_p):
                val = eval_expr(val_expr, state, ctx)
                state.write_value(path_expr, val, ctx)
    on_init = rules.get("on_init")
    if isinstance(on_init, str):
        execute_action(on_init, None, rules, state, ctx)
    else:
        run_projections(rules, state)
