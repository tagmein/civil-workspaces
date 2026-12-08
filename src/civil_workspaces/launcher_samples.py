"""Idempotent builders for runnable pure-Civil sample folders (Mouse and Todos)."""

from __future__ import annotations

import datetime as dt
import json
import os
from typing import Any

from .launcher_model import StateTree
from .launcher_rules import ensure_defaults, load_rules
from .types import infer_type_from_filename, validate_and_normalize


def _write_typed(path: str, value: Any) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fname = os.path.basename(path)
    tname = infer_type_from_filename(fname)
    if tname is None:
        raw = str(value).encode("utf-8")
        with open(path, "wb") as fh:
            fh.write(raw)
        return
    if tname == "str":
        raw = str(value).encode("utf-8")
    elif tname == "bool":
        raw = b"1" if bool(value) else b"0"
    elif tname in ("dict", "list", "record", "set") or tname.startswith(("list<", "dict<", "set<")):
        raw = (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8")
    else:
        raw = f"{value}\n".encode("utf-8")
    canon = validate_and_normalize(tname, raw).canonical_bytes
    with open(path, "wb") as fh:
        fh.write(canon)


def _normalize_existing_bools(root_dir: str) -> None:
    """Re-save any existing .bool files under root_dir using minimal canonical 1-byte storage."""
    if not os.path.isdir(root_dir):
        return
    for cur, _dirs, files in os.walk(root_dir):
        for fname in files:
            if not fname.endswith(".bool"):
                continue
            full = os.path.join(cur, fname)
            try:
                with open(full, "rb") as fh:
                    raw = fh.read()
                canon = validate_and_normalize("bool", raw).canonical_bytes
                if raw != canon:
                    with open(full, "wb") as fh:
                        fh.write(canon)
            except Exception:
                pass


def _build_mouse_levels() -> dict[str, dict[str, Any]]:
    return {
        "Level0.dict": {
            "title": "Level 1: Pantry Path",
            "grid": [
                "#############",
                "#...#.......#",
                "#.#.#.#####.#",
                "#.#...#...#.#",
                "#.###.#.#.#.#",
                "#.....#.#...#",
                "#####.#.###.#",
                "#...........#",
                "#############",
            ],
            "start": [1, 1],
            "exit": [11, 7],
            "nuts": [[3, 1], [1, 5], [9, 3]],
            "seeds": [[5, 1], [3, 5], [7, 5], [11, 3]],
            "next_level": "Level1.dict",
            "next_level_dir": "level1",
        },
        "Level1.dict": {
            "title": "Level 2: Cellar Crossroads",
            "grid": [
                "###############",
                "#...#.....#...#",
                "#.#.#.###.#.#.#",
                "#.#...#...#.#.#",
                "#.#####.###.#.#",
                "#.....#.....#.#",
                "###.#.#####.#.#",
                "#...#.........#",
                "###############",
            ],
            "start": [1, 1],
            "exit": [13, 1],
            "nuts": [[1, 7], [7, 3], [11, 1], [13, 5]],
            "seeds": [[3, 1], [9, 1], [5, 5], [9, 5], [7, 7]],
            "next_level": "Level2.dict",
            "next_level_dir": "level2",
        },
        "Level2.dict": {
            "title": "Level 3: Attic Vault",
            "grid": [
                "###############",
                "#.....#.......#",
                "#.###.#.#####.#",
                "#.#...#.#...#.#",
                "#.#.###.#.#.#.#",
                "#...#.....#...#",
                "###.#.#####.###",
                "#...#.#...#...#",
                "#.###.#.#.###.#",
                "#.......#.....#",
                "###############",
            ],
            "start": [1, 1],
            "exit": [13, 9],
            "nuts": [[3, 3], [1, 9], [11, 3], [11, 7], [7, 5]],
            "seeds": [[5, 1], [3, 5], [5, 7], [9, 5], [13, 1], [11, 9]],
            "next_level": "",
            "next_level_dir": "",
        },
    }


def _build_mouse_rules() -> dict[str, Any]:
    level_ref = "$app/Levels/{$session/level_file.str}"
    mouse_x_ref = "$session/{$session/level_dir.str}/mouse.x.u8"
    mouse_y_ref = "$session/{$session/level_dir.str}/mouse.y.u8"

    remaining_expr = {
        "$add": [
            {
                "$sub": [
                    {"$len": {"$index": [{"$get": level_ref}, "nuts"]}},
                    {"$len": {"$get": "$session/collected_nuts.list"}},
                ]
            },
            {
                "$sub": [
                    {"$len": {"$index": [{"$get": level_ref}, "seeds"]}},
                    {"$len": {"$get": "$session/collected_seeds.list"}},
                ]
            },
        ]
    }

    return {
        "session_defaults": {
            "$session/pid.u32": 0,
            "$session/level_file.str": "Level0.dict",
            "$session/level_dir.str": "level0",
            "$session/level_index.u8": 0,
            "$session/score.u32": 0,
            "$session/steps.u32": 0,
            "$session/collected_nuts.list": [],
            "$session/collected_seeds.list": [],
            "$session/game_won.bool": False,
            "$session/status.str": "Collect all nuts and seeds to unlock the exit!",
            "$session/{$session/level_dir.str}/mouse.x.u8": {
                "$index": [{"$index": [{"$get": level_ref}, "start"]}, 0]
            },
            "$session/{$session/level_dir.str}/mouse.y.u8": {
                "$index": [{"$index": [{"$get": level_ref}, "start"]}, 1]
            },
        },
        "key_bindings": {
            "Up": {"action": "move", "args": {"dx": 0, "dy": -1}},
            "w": {"action": "move", "args": {"dx": 0, "dy": -1}},
            "W": {"action": "move", "args": {"dx": 0, "dy": -1}},
            "Down": {"action": "move", "args": {"dx": 0, "dy": 1}},
            "s": {"action": "move", "args": {"dx": 0, "dy": 1}},
            "S": {"action": "move", "args": {"dx": 0, "dy": 1}},
            "Left": {"action": "move", "args": {"dx": -1, "dy": 0}},
            "a": {"action": "move", "args": {"dx": -1, "dy": 0}},
            "A": {"action": "move", "args": {"dx": -1, "dy": 0}},
            "Right": {"action": "move", "args": {"dx": 1, "dy": 0}},
            "d": {"action": "move", "args": {"dx": 1, "dy": 0}},
            "D": {"action": "move", "args": {"dx": 1, "dy": 0}},
            "r": "reset_level",
            "R": "reset_level",
        },
        "actions": {
            "move": [
                {
                    "op": "if",
                    "cond": {"$not": {"$get": "$session/game_won.bool"}},
                    "then": [
                        {
                            "op": "let",
                            "vars": [
                                {"name": "lvl", "value": {"$get": level_ref}},
                                {"name": "mx", "value": {"$get": mouse_x_ref}},
                                {"name": "my", "value": {"$get": mouse_y_ref}},
                                {"name": "nx", "value": {"$add": [{"$var": "mx"}, {"$var": "dx"}]}},
                                {"name": "ny", "value": {"$add": [{"$var": "my"}, {"$var": "dy"}]}},
                                {"name": "pos", "value": [{"$var": "nx"}, {"$var": "ny"}]},
                                {
                                    "name": "tile",
                                    "value": {
                                        "$grid_at": [
                                            {"$index": [{"$var": "lvl"}, "grid"]},
                                            {"$var": "nx"},
                                            {"$var": "ny"},
                                        ]
                                    },
                                },
                            ],
                            "do": [
                                {
                                    "op": "if",
                                    "cond": {"$eq": [{"$var": "tile"}, "."]},
                                    "then": [
                                        {"op": "set", "path": mouse_x_ref, "value": {"$var": "nx"}},
                                        {"op": "set", "path": mouse_y_ref, "value": {"$var": "ny"}},
                                        {
                                            "op": "set",
                                            "path": "$session/steps.u32",
                                            "value": {"$add": [{"$get": "$session/steps.u32"}, 1]},
                                        },
                                        {
                                            "op": "set",
                                            "path": "$session/status.str",
                                            "value": "Scampering through the maze...",
                                        },
                                        {
                                            "op": "if",
                                            "cond": {
                                                "$and": [
                                                    {
                                                        "$in": [
                                                            {"$var": "pos"},
                                                            {"$index": [{"$var": "lvl"}, "nuts"]},
                                                        ]
                                                    },
                                                    {
                                                        "$not": {
                                                            "$in": [
                                                                {"$var": "pos"},
                                                                {"$get": "$session/collected_nuts.list"},
                                                            ]
                                                        }
                                                    },
                                                ]
                                            },
                                            "then": [
                                                {
                                                    "op": "list_append_unique",
                                                    "path": "$session/collected_nuts.list",
                                                    "value": {"$var": "pos"},
                                                },
                                                {
                                                    "op": "set",
                                                    "path": "$session/score.u32",
                                                    "value": {"$add": [{"$get": "$session/score.u32"}, 25]},
                                                },
                                                {
                                                    "op": "set",
                                                    "path": "$session/status.str",
                                                    "value": "Crunched a golden nut! (+25)",
                                                },
                                            ],
                                        },
                                        {
                                            "op": "if",
                                            "cond": {
                                                "$and": [
                                                    {
                                                        "$in": [
                                                            {"$var": "pos"},
                                                            {"$index": [{"$var": "lvl"}, "seeds"]},
                                                        ]
                                                    },
                                                    {
                                                        "$not": {
                                                            "$in": [
                                                                {"$var": "pos"},
                                                                {"$get": "$session/collected_seeds.list"},
                                                            ]
                                                        }
                                                    },
                                                ]
                                            },
                                            "then": [
                                                {
                                                    "op": "list_append_unique",
                                                    "path": "$session/collected_seeds.list",
                                                    "value": {"$var": "pos"},
                                                },
                                                {
                                                    "op": "set",
                                                    "path": "$session/score.u32",
                                                    "value": {"$add": [{"$get": "$session/score.u32"}, 10]},
                                                },
                                                {
                                                    "op": "set",
                                                    "path": "$session/status.str",
                                                    "value": "Nibbled a tasty seed! (+10)",
                                                },
                                            ],
                                        },
                                        {
                                            "op": "let",
                                            "vars": [
                                                {
                                                    "name": "left",
                                                    "value": {
                                                        "$add": [
                                                            {
                                                                "$sub": [
                                                                    {"$len": {"$index": [{"$var": "lvl"}, "nuts"]}},
                                                                    {"$len": {"$get": "$session/collected_nuts.list"}},
                                                                ]
                                                            },
                                                            {
                                                                "$sub": [
                                                                    {"$len": {"$index": [{"$var": "lvl"}, "seeds"]}},
                                                                    {"$len": {"$get": "$session/collected_seeds.list"}},
                                                                ]
                                                            },
                                                        ]
                                                    },
                                                }
                                            ],
                                            "do": [
                                                {
                                                    "op": "if",
                                                    "cond": {
                                                        "$eq": [
                                                            {"$var": "pos"},
                                                            {"$index": [{"$var": "lvl"}, "exit"]},
                                                        ]
                                                    },
                                                    "then": [
                                                        {
                                                            "op": "if",
                                                            "cond": {"$eq": [{"$var": "left"}, 0]},
                                                            "then": [
                                                                {
                                                                    "op": "let",
                                                                    "vars": [
                                                                        {
                                                                            "name": "next_file",
                                                                            "value": {"$index": [{"$var": "lvl"}, "next_level", ""]},
                                                                        },
                                                                        {
                                                                            "name": "next_dir",
                                                                            "value": {"$index": [{"$var": "lvl"}, "next_level_dir", ""]},
                                                                        },
                                                                    ],
                                                                    "do": [
                                                                        {
                                                                            "op": "if",
                                                                            "cond": {"$ne": [{"$var": "next_file"}, ""]},
                                                                            "then": [
                                                                                {
                                                                                    "op": "set",
                                                                                    "path": "$session/score.u32",
                                                                                    "value": {"$add": [{"$get": "$session/score.u32"}, 100]},
                                                                                },
                                                                                {"op": "set", "path": "$session/level_file.str", "value": {"$var": "next_file"}},
                                                                                {"op": "set", "path": "$session/level_dir.str", "value": {"$var": "next_dir"}},
                                                                                {
                                                                                    "op": "set",
                                                                                    "path": "$session/level_index.u8",
                                                                                    "value": {"$add": [{"$get": "$session/level_index.u8"}, 1]},
                                                                                },
                                                                                {"op": "set", "path": "$session/collected_nuts.list", "value": []},
                                                                                {"op": "set", "path": "$session/collected_seeds.list", "value": []},
                                                                                {
                                                                                    "op": "let",
                                                                                    "vars": [{"name": "next_lvl", "value": {"$get": level_ref}}],
                                                                                    "do": [
                                                                                        {
                                                                                            "op": "set",
                                                                                            "path": mouse_x_ref,
                                                                                            "value": {"$index": [{"$index": [{"$var": "next_lvl"}, "start"]}, 0]},
                                                                                        },
                                                                                        {
                                                                                            "op": "set",
                                                                                            "path": mouse_y_ref,
                                                                                            "value": {"$index": [{"$index": [{"$var": "next_lvl"}, "start"]}, 1]},
                                                                                        },
                                                                                        {
                                                                                            "op": "set",
                                                                                            "path": "$session/status.str",
                                                                                            "value": {
                                                                                                "$concat": [
                                                                                                    "Level cleared! (+100) Entered ",
                                                                                                    {"$index": [{"$var": "next_lvl"}, "title", "Next Level"]},
                                                                                                    "!",
                                                                                                ]
                                                                                            },
                                                                                        },
                                                                                    ],
                                                                                },
                                                                            ],
                                                                            "else": [
                                                                                {
                                                                                    "op": "set",
                                                                                    "path": "$session/score.u32",
                                                                                    "value": {"$add": [{"$get": "$session/score.u32"}, 200]},
                                                                                },
                                                                                {"op": "set", "path": "$session/game_won.bool", "value": True},
                                                                                {
                                                                                    "op": "set",
                                                                                    "path": "$session/status.str",
                                                                                    "value": "All levels conquered! The mouse has a full pantry!",
                                                                                },
                                                                            ],
                                                                        }
                                                                    ],
                                                                }
                                                            ],
                                                            "else": [
                                                                {
                                                                    "op": "set",
                                                                    "path": "$session/status.str",
                                                                    "value": {
                                                                        "$concat": [
                                                                            "Exit locked! Collect ",
                                                                            {"$var": "left"},
                                                                            " more item(s) first.",
                                                                        ]
                                                                    },
                                                                }
                                                            ],
                                                        }
                                                    ],
                                                }
                                            ],
                                        },
                                    ],
                                    "else": [
                                        {
                                            "op": "set",
                                            "path": "$session/status.str",
                                            "value": "Bonk! That's a maze wall.",
                                        }
                                    ],
                                }
                            ],
                        }
                    ],
                }
            ],
            "reset_level": [
                {
                    "op": "let",
                    "vars": [{"name": "lvl", "value": {"$get": level_ref}}],
                    "do": [
                        {
                            "op": "set",
                            "path": mouse_x_ref,
                            "value": {"$index": [{"$index": [{"$var": "lvl"}, "start"]}, 0]},
                        },
                        {
                            "op": "set",
                            "path": mouse_y_ref,
                            "value": {"$index": [{"$index": [{"$var": "lvl"}, "start"]}, 1]},
                        },
                        {"op": "set", "path": "$session/collected_nuts.list", "value": []},
                        {"op": "set", "path": "$session/collected_seeds.list", "value": []},
                        {"op": "set", "path": "$session/game_won.bool", "value": False},
                        {
                            "op": "set",
                            "path": "$session/status.str",
                            "value": "Level reset — collect all nuts and seeds!",
                        },
                    ],
                }
            ],
            "new_game": [
                {"op": "set", "path": "$session/level_file.str", "value": "Level0.dict"},
                {"op": "set", "path": "$session/level_dir.str", "value": "level0"},
                {"op": "set", "path": "$session/level_index.u8", "value": 0},
                {"op": "set", "path": "$session/score.u32", "value": 0},
                {"op": "set", "path": "$session/steps.u32", "value": 0},
                {"op": "set", "path": "$session/collected_nuts.list", "value": []},
                {"op": "set", "path": "$session/collected_seeds.list", "value": []},
                {"op": "set", "path": "$session/game_won.bool", "value": False},
                {
                    "op": "let",
                    "vars": [{"name": "lvl", "value": {"$get": "$app/Levels/Level0.dict"}}],
                    "do": [
                        {
                            "op": "set",
                            "path": "$session/level0/mouse.x.u8",
                            "value": {"$index": [{"$index": [{"$var": "lvl"}, "start"]}, 0]},
                        },
                        {
                            "op": "set",
                            "path": "$session/level0/mouse.y.u8",
                            "value": {"$index": [{"$index": [{"$var": "lvl"}, "start"]}, 1]},
                        },
                    ],
                },
                {
                    "op": "set",
                    "path": "$session/status.str",
                    "value": "New game started! Collect all nuts and seeds.",
                },
            ],
        },
        "projections": [
            {
                "target": "$session/level_title.str",
                "value": {"$index": [{"$get": level_ref}, "title", "Level 1"]},
            },
            {
                "target": "$session/level_display.u8",
                "value": {"$add": [{"$get": "$session/level_index.u8"}, 1]},
            },
            {
                "target": "$session/items_remaining.u16",
                "value": remaining_expr,
            },
            {
                "target": "$session/draw.list",
                "value": {
                    "$grid_scene": {
                        "logical_width": 660,
                        "logical_height": 460,
                        "padding": 18,
                        "bg": "#161320",
                        "grid": {"$index": [{"$get": level_ref}, "grid"]},
                        "tile_styles": {
                            "#": {
                                "fill": "#322b48",
                                "stroke": "#4b416a",
                                "stroke_width": 1.2,
                                "inset": 0.05,
                                "radius_ratio": 0.18,
                            },
                            ".": {
                                "fill": "#1e1a2e",
                                "inset": 0.02,
                                "radius_ratio": 0.1,
                            },
                        },
                        "markers": [
                            {
                                "when": {"$gt": [{"$get": "$session/items_remaining.u16"}, 0]},
                                "coord": {"$index": [{"$get": level_ref}, "exit"]},
                                "shapes": [
                                    {
                                        "type": "rect",
                                        "x": 0.12,
                                        "y": 0.12,
                                        "w": 0.76,
                                        "h": 0.76,
                                        "radius": 0.18,
                                        "fill": "#3b2f4a",
                                        "stroke": "#e5a50a",
                                        "stroke_width": 0.07,
                                    },
                                    {
                                        "type": "rect",
                                        "x": 0.32,
                                        "y": 0.44,
                                        "w": 0.36,
                                        "h": 0.30,
                                        "radius": 0.06,
                                        "fill": "#e5a50a",
                                    },
                                    {
                                        "type": "circle",
                                        "cx": 0.50,
                                        "cy": 0.38,
                                        "r": 0.13,
                                        "stroke": "#e5a50a",
                                        "stroke_width": 0.06,
                                    },
                                ],
                            },
                            {
                                "when": {"$eq": [{"$get": "$session/items_remaining.u16"}, 0]},
                                "coord": {"$index": [{"$get": level_ref}, "exit"]},
                                "shapes": [
                                    {
                                        "type": "rect",
                                        "x": 0.08,
                                        "y": 0.08,
                                        "w": 0.84,
                                        "h": 0.84,
                                        "radius": 0.20,
                                        "fill": "#26a269",
                                        "stroke": "#8ff0a4",
                                        "stroke_width": 0.08,
                                    },
                                    {
                                        "type": "circle",
                                        "cx": 0.50,
                                        "cy": 0.50,
                                        "r": 0.22,
                                        "fill": "#8ff0a4",
                                    },
                                ],
                            },
                            {
                                "coords": {"$index": [{"$get": level_ref}, "nuts"]},
                                "exclude": {"$get": "$session/collected_nuts.list"},
                                "shapes": [
                                    {
                                        "type": "ellipse",
                                        "cx": 0.50,
                                        "cy": 0.58,
                                        "rx": 0.23,
                                        "ry": 0.25,
                                        "fill": "#c67628",
                                        "stroke": "#f3b562",
                                        "stroke_width": 0.03,
                                    },
                                    {
                                        "type": "ellipse",
                                        "cx": 0.50,
                                        "cy": 0.36,
                                        "rx": 0.27,
                                        "ry": 0.12,
                                        "fill": "#6e3b17",
                                    },
                                    {
                                        "type": "line",
                                        "x1": 0.50,
                                        "y1": 0.16,
                                        "x2": 0.54,
                                        "y2": 0.28,
                                        "stroke": "#6e3b17",
                                        "stroke_width": 0.07,
                                    },
                                ],
                            },
                            {
                                "coords": {"$index": [{"$get": level_ref}, "seeds"]},
                                "exclude": {"$get": "$session/collected_seeds.list"},
                                "shapes": [
                                    {
                                        "type": "ellipse",
                                        "cx": 0.50,
                                        "cy": 0.52,
                                        "rx": 0.16,
                                        "ry": 0.24,
                                        "fill": "#f5c211",
                                        "stroke": "#865e00",
                                        "stroke_width": 0.04,
                                    },
                                    {
                                        "type": "line",
                                        "x1": 0.50,
                                        "y1": 0.35,
                                        "x2": 0.50,
                                        "y2": 0.69,
                                        "stroke": "#fff6bf",
                                        "stroke_width": 0.05,
                                    },
                                ],
                            },
                        ],
                        "entities": [
                            {
                                "x": {"$get": mouse_x_ref},
                                "y": {"$get": mouse_y_ref},
                                "shapes": [
                                    {
                                        "type": "line",
                                        "x1": 0.14,
                                        "y1": 0.72,
                                        "x2": 0.30,
                                        "y2": 0.62,
                                        "stroke": "#f29cb8",
                                        "stroke_width": 0.07,
                                    },
                                    {
                                        "type": "circle",
                                        "cx": 0.34,
                                        "cy": 0.28,
                                        "r": 0.16,
                                        "fill": "#a5a0b8",
                                    },
                                    {
                                        "type": "circle",
                                        "cx": 0.66,
                                        "cy": 0.28,
                                        "r": 0.16,
                                        "fill": "#a5a0b8",
                                    },
                                    {
                                        "type": "circle",
                                        "cx": 0.34,
                                        "cy": 0.28,
                                        "r": 0.09,
                                        "fill": "#f29cb8",
                                    },
                                    {
                                        "type": "circle",
                                        "cx": 0.66,
                                        "cy": 0.28,
                                        "r": 0.09,
                                        "fill": "#f29cb8",
                                    },
                                    {
                                        "type": "circle",
                                        "cx": 0.50,
                                        "cy": 0.54,
                                        "r": 0.28,
                                        "fill": "#d5d1e3",
                                        "stroke": "#7f7996",
                                        "stroke_width": 0.04,
                                    },
                                    {
                                        "type": "circle",
                                        "cx": 0.41,
                                        "cy": 0.48,
                                        "r": 0.05,
                                        "fill": "#1a1726",
                                    },
                                    {
                                        "type": "circle",
                                        "cx": 0.59,
                                        "cy": 0.48,
                                        "r": 0.05,
                                        "fill": "#1a1726",
                                    },
                                    {
                                        "type": "circle",
                                        "cx": 0.50,
                                        "cy": 0.62,
                                        "r": 0.06,
                                        "fill": "#f66151",
                                    },
                                    {
                                        "type": "line",
                                        "x1": 0.24,
                                        "y1": 0.60,
                                        "x2": 0.42,
                                        "y2": 0.62,
                                        "stroke": "#6e6885",
                                        "stroke_width": 0.03,
                                    },
                                    {
                                        "type": "line",
                                        "x1": 0.58,
                                        "y1": 0.62,
                                        "x2": 0.76,
                                        "y2": 0.60,
                                        "stroke": "#6e6885",
                                        "stroke_width": 0.03,
                                    },
                                ],
                            }
                        ],
                    }
                },
            },
        ],
    }


def _write_hud_stat_instance(
    folder: str, label: str, value_tmpl: str, accent: str
) -> None:
    _write_typed(os.path.join(folder, "use.str"), "Components/HudStat.chain")
    _write_typed(os.path.join(folder, "prop.label.str"), label)
    _write_typed(os.path.join(folder, "prop.value.str"), value_tmpl)
    _write_typed(os.path.join(folder, "prop.accent.str"), accent)


def populate_mouse_app(mouse_dir: str) -> None:
    """Populate a pure-Civil Mouse maze game folder using exploded primitives & .chain/.block folders."""
    os.makedirs(mouse_dir, exist_ok=True)
    _write_typed(os.path.join(mouse_dir, "name.str"), "Mouse")
    if not os.path.isfile(os.path.join(mouse_dir, "created.date")):
        _write_typed(os.path.join(mouse_dir, "created.date"), dt.date.today().isoformat())
    _write_typed(os.path.join(mouse_dir, "session.mode.str"), "isolated")
    _write_typed(os.path.join(mouse_dir, "window.width.u16"), 780)
    _write_typed(os.path.join(mouse_dir, "window.height.u16"), 660)
    _write_typed(os.path.join(mouse_dir, "window.resizable.bool"), True)

    # Levels
    levels_dir = os.path.join(mouse_dir, "Levels")
    for fname, payload in _build_mouse_levels().items():
        _write_typed(os.path.join(levels_dir, fname), payload)

    # Reusable HudStat component folder
    hud = os.path.join(mouse_dir, "Components", "HudStat.chain")
    _write_typed(os.path.join(hud, "direction.str"), "vertical")
    _write_typed(os.path.join(hud, "gap.u8"), 2)
    _write_typed(os.path.join(hud, "padding_x.u8"), 12)
    _write_typed(os.path.join(hud, "padding_y.u8"), 6)
    _write_typed(os.path.join(hud, "bg.str"), "#252036")
    _write_typed(os.path.join(hud, "radius.u8"), 10)
    _write_typed(os.path.join(hud, "border_color.str"), "#3b3354")
    _write_typed(os.path.join(hud, "border_width.u8"), 1)
    _write_typed(os.path.join(hud, "align.str"), "center")

    hud_lbl = os.path.join(hud, "01_Label.block")
    _write_typed(os.path.join(hud_lbl, "kind.str"), "text")
    _write_typed(os.path.join(hud_lbl, "text.str"), "{$props/label}")
    _write_typed(os.path.join(hud_lbl, "font_size.u16"), 10)
    _write_typed(os.path.join(hud_lbl, "font_weight.str"), "bold")
    _write_typed(os.path.join(hud_lbl, "color.str"), "#a9a2bd")
    _write_typed(os.path.join(hud_lbl, "text_align.str"), "center")
    _write_typed(os.path.join(hud_lbl, "align.str"), "center")

    hud_val = os.path.join(hud, "02_Value.block")
    _write_typed(os.path.join(hud_val, "kind.str"), "text")
    _write_typed(os.path.join(hud_val, "text.str"), "{$props/value}")
    _write_typed(os.path.join(hud_val, "font_size.u16"), 16)
    _write_typed(os.path.join(hud_val, "font_weight.str"), "bold")
    _write_typed(os.path.join(hud_val, "color.str"), "{$props/accent}")
    _write_typed(os.path.join(hud_val, "text_align.str"), "center")
    _write_typed(os.path.join(hud_val, "align.str"), "center")

    # Root View.chain
    view = os.path.join(mouse_dir, "View.chain")
    _write_typed(os.path.join(view, "direction.str"), "vertical")
    _write_typed(os.path.join(view, "gap.u8"), 12)
    _write_typed(os.path.join(view, "padding.u8"), 16)
    _write_typed(os.path.join(view, "bg.str"), "#120f1c")
    _write_typed(os.path.join(view, "expand.bool"), True)

    hdr = os.path.join(view, "01_Header.chain")
    _write_typed(os.path.join(hdr, "direction.str"), "horizontal")
    _write_typed(os.path.join(hdr, "gap.u8"), 8)
    _write_typed(os.path.join(hdr, "align.str"), "fill")

    title_blk = os.path.join(hdr, "01_Title.block")
    _write_typed(os.path.join(title_blk, "kind.str"), "text")
    _write_typed(os.path.join(title_blk, "text.str"), "{$session/level_title.str}")
    _write_typed(os.path.join(title_blk, "font_size.u16"), 20)
    _write_typed(os.path.join(title_blk, "font_weight.str"), "bold")
    _write_typed(os.path.join(title_blk, "color.str"), "#f2eefc")
    _write_typed(os.path.join(title_blk, "align.str"), "center")

    spacer_blk = os.path.join(hdr, "02_Spacer.block")
    _write_typed(os.path.join(spacer_blk, "kind.str"), "spacer")

    _write_hud_stat_instance(
        os.path.join(hdr, "03_LevelStat.chain"),
        "LEVEL",
        "{$session/level_display.u8}/3",
        "#99c1f1",
    )
    _write_hud_stat_instance(
        os.path.join(hdr, "04_ItemsStat.chain"),
        "LEFT",
        "{$session/items_remaining.u16}",
        "#f6d32d",
    )
    _write_hud_stat_instance(
        os.path.join(hdr, "05_ScoreStat.chain"),
        "SCORE",
        "{$session/score.u32}",
        "#8ff0a4",
    )
    _write_hud_stat_instance(
        os.path.join(hdr, "06_StepsStat.chain"),
        "STEPS",
        "{$session/steps.u32}",
        "#dc8add",
    )

    reset_btn = os.path.join(hdr, "07_ResetBtn.block")
    _write_typed(os.path.join(reset_btn, "kind.str"), "button")
    _write_typed(os.path.join(reset_btn, "text.str"), "Reset")
    _write_typed(os.path.join(reset_btn, "action.str"), "reset_level")
    _write_typed(os.path.join(reset_btn, "bg.str"), "#362d4f")
    _write_typed(os.path.join(reset_btn, "color.str"), "#efeaff")
    _write_typed(os.path.join(reset_btn, "radius.u8"), 10)
    _write_typed(os.path.join(reset_btn, "padding_x.u8"), 12)
    _write_typed(os.path.join(reset_btn, "padding_y.u8"), 8)
    _write_typed(os.path.join(reset_btn, "align.str"), "center")

    # Victory Banner (visible when game_won.bool == true)
    win = os.path.join(view, "02_VictoryBanner.chain")
    _write_typed(os.path.join(win, "direction.str"), "horizontal")
    _write_typed(os.path.join(win, "gap.u8"), 12)
    _write_typed(os.path.join(win, "padding.u8"), 12)
    _write_typed(os.path.join(win, "bg.str"), "#1f4d3a")
    _write_typed(os.path.join(win, "radius.u8"), 10)
    _write_typed(os.path.join(win, "border_color.str"), "#57e389")
    _write_typed(os.path.join(win, "border_width.u8"), 1)
    _write_typed(
        os.path.join(win, "visible_when.dict"),
        {"$eq": [{"$get": "$session/game_won.bool"}, True]},
    )

    win_msg = os.path.join(win, "01_WinText.block")
    _write_typed(os.path.join(win_msg, "kind.str"), "text")
    _write_typed(
        os.path.join(win_msg, "text.str"),
        "Victory! Final score: {$session/score.u32} in {$session/steps.u32} steps!",
    )
    _write_typed(os.path.join(win_msg, "font_size.u16"), 15)
    _write_typed(os.path.join(win_msg, "font_weight.str"), "bold")
    _write_typed(os.path.join(win_msg, "color.str"), "#d6ffe7")
    _write_typed(os.path.join(win_msg, "expand.bool"), True)
    _write_typed(os.path.join(win_msg, "align.str"), "center")

    win_btn = os.path.join(win, "02_PlayAgainBtn.block")
    _write_typed(os.path.join(win_btn, "kind.str"), "button")
    _write_typed(os.path.join(win_btn, "text.str"), "Play Again")
    _write_typed(os.path.join(win_btn, "action.str"), "new_game")
    _write_typed(os.path.join(win_btn, "bg.str"), "#2ec27e")
    _write_typed(os.path.join(win_btn, "color.str"), "#0d261a")
    _write_typed(os.path.join(win_btn, "font_weight.str"), "bold")
    _write_typed(os.path.join(win_btn, "radius.u8"), 8)
    _write_typed(os.path.join(win_btn, "padding_x.u8"), 12)
    _write_typed(os.path.join(win_btn, "padding_y.u8"), 6)
    _write_typed(os.path.join(win_btn, "align.str"), "center")

    # Maze Canvas
    canvas = os.path.join(view, "03_MazeCanvas.block")
    _write_typed(os.path.join(canvas, "kind.str"), "canvas")
    _write_typed(os.path.join(canvas, "bind.str"), "$session/draw.list")
    _write_typed(os.path.join(canvas, "expand.bool"), True)
    _write_typed(os.path.join(canvas, "logical_width.u16"), 660)
    _write_typed(os.path.join(canvas, "logical_height.u16"), 460)
    _write_typed(os.path.join(canvas, "bg.str"), "#161320")
    _write_typed(os.path.join(canvas, "radius.u8"), 12)

    # Footer Status Bar
    ftr = os.path.join(view, "04_Footer.chain")
    _write_typed(os.path.join(ftr, "direction.str"), "horizontal")
    _write_typed(os.path.join(ftr, "gap.u8"), 12)
    _write_typed(os.path.join(ftr, "padding_x.u8"), 10)
    _write_typed(os.path.join(ftr, "padding_y.u8"), 6)
    _write_typed(os.path.join(ftr, "bg.str"), "#1d192b")
    _write_typed(os.path.join(ftr, "radius.u8"), 8)

    ftr_status = os.path.join(ftr, "01_Status.block")
    _write_typed(os.path.join(ftr_status, "kind.str"), "text")
    _write_typed(os.path.join(ftr_status, "text.str"), "{$session/status.str}")
    _write_typed(os.path.join(ftr_status, "font_size.u16"), 13)
    _write_typed(os.path.join(ftr_status, "color.str"), "#e6e1f5")
    _write_typed(os.path.join(ftr_status, "expand.bool"), True)
    _write_typed(os.path.join(ftr_status, "align.str"), "center")

    ftr_hint = os.path.join(ftr, "02_ControlsHint.block")
    _write_typed(os.path.join(ftr_hint, "kind.str"), "text")
    _write_typed(os.path.join(ftr_hint, "text.str"), "Arrows / WASD: Move · R: Reset")
    _write_typed(os.path.join(ftr_hint, "font_size.u16"), 12)
    _write_typed(os.path.join(ftr_hint, "color.str"), "#9d95b5")
    _write_typed(os.path.join(ftr_hint, "align.str"), "center")

    # Rules
    _write_typed(os.path.join(mouse_dir, "rules.dict"), _build_mouse_rules())

    # Initialize session0 cleanly (fixing unplayable [0, 0] placeholder if present)
    sess0 = os.path.join(mouse_dir, "Sessions", "session0")
    x_path = os.path.join(sess0, "level0", "mouse.x.u8")
    y_path = os.path.join(sess0, "level0", "mouse.y.u8")
    state = StateTree(mouse_dir, sess0)
    if not os.path.isfile(x_path) or (
        state.read_file_value(x_path, 0) == 0 and state.read_file_value(y_path, 0) == 0
    ):
        _write_typed(x_path, 1)
        _write_typed(y_path, 1)
    state.invalidate_path(mouse_dir)
    _normalize_existing_bools(os.path.join(mouse_dir, "Sessions"))
    rules = load_rules(mouse_dir, state)
    ensure_defaults(rules, state)


def _build_todos_rules() -> dict[str, Any]:
    total_expr = {"$count_items": {"parent": "$app/Items"}}
    done_expr = {"$count_items": {"parent": "$app/Items", "where": {"$get": "$item/done.bool"}}}
    return {
        "defaults": {
            "$app/draft.str": "",
        },
        "actions": {
            "add_task": [
                {
                    "op": "let",
                    "vars": [{"name": "clean", "value": {"$trim": {"$get": "$app/draft.str"}}}],
                    "do": [
                        {
                            "op": "if",
                            "cond": {"$ne": [{"$var": "clean"}, ""]},
                            "then": [
                                {
                                    "op": "create_item_folder",
                                    "parent": "$app/Items",
                                    "prefix": "task",
                                    "files": {
                                        "title.str": {"$var": "clean"},
                                        "done.bool": False,
                                        "created.date": {"$today": True},
                                    },
                                },
                                {"op": "set", "path": "$app/draft.str", "value": ""},
                            ],
                        }
                    ],
                }
            ],
            "delete_task": [
                {"op": "delete_path", "path": "$item"},
            ],
            "clear_completed": [
                {"op": "delete_where", "parent": "$app/Items", "where": {"$get": "$item/done.bool"}},
            ],
        },
        "projections": [
            {"target": "$app/total_count.u16", "value": total_expr},
            {"target": "$app/done_count.u16", "value": done_expr},
            {"target": "$app/remaining_count.u16", "value": {"$sub": [total_expr, done_expr]}},
        ],
    }


def populate_todos_app(todos_dir: str, *, reset_items: bool = False) -> None:
    """Populate a pure-Civil shared-state Todos checklist folder."""
    os.makedirs(todos_dir, exist_ok=True)
    today = dt.date.today().isoformat()
    _write_typed(os.path.join(todos_dir, "name.str"), "Civil Todos")
    if not os.path.isfile(os.path.join(todos_dir, "created.date")):
        _write_typed(os.path.join(todos_dir, "created.date"), today)
    _write_typed(os.path.join(todos_dir, "session.mode.str"), "shared")
    _write_typed(os.path.join(todos_dir, "window.width.u16"), 520)
    _write_typed(os.path.join(todos_dir, "window.height.u16"), 640)
    _write_typed(os.path.join(todos_dir, "window.resizable.bool"), True)
    if not os.path.isfile(os.path.join(todos_dir, "draft.str")):
        _write_typed(os.path.join(todos_dir, "draft.str"), "")

    # Reusable TaskRow component folder
    row_comp = os.path.join(todos_dir, "Components", "TaskRow.chain")
    _write_typed(os.path.join(row_comp, "direction.str"), "horizontal")
    _write_typed(os.path.join(row_comp, "gap.u8"), 10)
    _write_typed(os.path.join(row_comp, "padding.u8"), 10)
    _write_typed(os.path.join(row_comp, "bg.str"), "#252333")
    _write_typed(os.path.join(row_comp, "radius.u8"), 10)
    _write_typed(os.path.join(row_comp, "border_color.str"), "#38354a")
    _write_typed(os.path.join(row_comp, "border_width.u8"), 1)

    chk = os.path.join(row_comp, "01_Done.block")
    _write_typed(os.path.join(chk, "kind.str"), "checkbox")
    _write_typed(os.path.join(chk, "bind.str"), "$item/done.bool")
    _write_typed(os.path.join(chk, "align.str"), "center")

    ttl = os.path.join(row_comp, "02_Title.block")
    _write_typed(os.path.join(ttl, "kind.str"), "text")
    _write_typed(os.path.join(ttl, "text.str"), "{$item/title.str}")
    _write_typed(os.path.join(ttl, "expand.bool"), True)
    _write_typed(os.path.join(ttl, "align.str"), "center")
    _write_typed(os.path.join(ttl, "font_size.u16"), 15)
    _write_typed(os.path.join(ttl, "color.str"), "#f2f0f8")
    _write_typed(os.path.join(ttl, "strikethrough_when.str"), "$item/done.bool")

    dt_blk = os.path.join(row_comp, "03_Date.block")
    _write_typed(os.path.join(dt_blk, "kind.str"), "text")
    _write_typed(os.path.join(dt_blk, "text.str"), "{$item/created.date}")
    _write_typed(os.path.join(dt_blk, "align.str"), "center")
    _write_typed(os.path.join(dt_blk, "font_size.u16"), 11)
    _write_typed(os.path.join(dt_blk, "color.str"), "#938da8")

    del_blk = os.path.join(row_comp, "04_Delete.block")
    _write_typed(os.path.join(del_blk, "kind.str"), "button")
    _write_typed(os.path.join(del_blk, "text.str"), "✕")
    _write_typed(os.path.join(del_blk, "action.str"), "delete_task")
    _write_typed(os.path.join(del_blk, "align.str"), "center")
    _write_typed(os.path.join(del_blk, "bg.str"), "#3a2530")
    _write_typed(os.path.join(del_blk, "color.str"), "#ff7b7b")
    _write_typed(os.path.join(del_blk, "radius.u8"), 8)
    _write_typed(os.path.join(del_blk, "padding_x.u8"), 8)
    _write_typed(os.path.join(del_blk, "padding_y.u8"), 4)

    # Root View.chain
    view = os.path.join(todos_dir, "View.chain")
    _write_typed(os.path.join(view, "direction.str"), "vertical")
    _write_typed(os.path.join(view, "gap.u8"), 14)
    _write_typed(os.path.join(view, "padding.u8"), 18)
    _write_typed(os.path.join(view, "expand.bool"), True)

    hdr = os.path.join(view, "01_Header.chain")
    _write_typed(os.path.join(hdr, "direction.str"), "vertical")
    _write_typed(os.path.join(hdr, "gap.u8"), 2)

    h_title = os.path.join(hdr, "01_Title.block")
    _write_typed(os.path.join(h_title, "kind.str"), "text")
    _write_typed(os.path.join(h_title, "text.str"), "{$app/name.str}")
    _write_typed(os.path.join(h_title, "font_size.u16"), 24)
    _write_typed(os.path.join(h_title, "font_weight.str"), "bold")

    h_sub = os.path.join(hdr, "02_Summary.block")
    _write_typed(os.path.join(h_sub, "kind.str"), "text")
    _write_typed(
        os.path.join(h_sub, "text.str"),
        "{$app/remaining_count.u16} remaining · {$app/done_count.u16} completed",
    )
    _write_typed(os.path.join(h_sub, "font_size.u16"), 13)
    _write_typed(os.path.join(h_sub, "color.str"), "#a39db8")

    comp = os.path.join(view, "02_Composer.chain")
    _write_typed(os.path.join(comp, "direction.str"), "horizontal")
    _write_typed(os.path.join(comp, "gap.u8"), 8)

    draft_inp = os.path.join(comp, "01_DraftInput.block")
    _write_typed(os.path.join(draft_inp, "kind.str"), "input")
    _write_typed(os.path.join(draft_inp, "bind.str"), "$app/draft.str")
    _write_typed(os.path.join(draft_inp, "placeholder.str"), "What needs to be done?")
    _write_typed(os.path.join(draft_inp, "on_submit.str"), "add_task")
    _write_typed(os.path.join(draft_inp, "expand.bool"), True)
    _write_typed(os.path.join(draft_inp, "align.str"), "center")

    add_btn = os.path.join(comp, "02_AddButton.block")
    _write_typed(os.path.join(add_btn, "kind.str"), "button")
    _write_typed(os.path.join(add_btn, "text.str"), "Add")
    _write_typed(os.path.join(add_btn, "action.str"), "add_task")
    _write_typed(os.path.join(add_btn, "align.str"), "center")
    _write_typed(os.path.join(add_btn, "bg.str"), "#3584e4")
    _write_typed(os.path.join(add_btn, "color.str"), "#ffffff")
    _write_typed(os.path.join(add_btn, "font_weight.str"), "bold")
    _write_typed(os.path.join(add_btn, "radius.u8"), 8)
    _write_typed(os.path.join(add_btn, "padding_x.u8"), 14)
    _write_typed(os.path.join(add_btn, "padding_y.u8"), 8)

    tlist = os.path.join(view, "03_TaskList.chain")
    _write_typed(os.path.join(tlist, "direction.str"), "vertical")
    _write_typed(os.path.join(tlist, "gap.u8"), 8)
    _write_typed(os.path.join(tlist, "scroll.bool"), True)
    _write_typed(os.path.join(tlist, "expand.bool"), True)
    _write_typed(os.path.join(tlist, "for_each.str"), "$app/Items")
    _write_typed(os.path.join(tlist, "empty_text.str"), "No tasks yet — add one above!")

    trow = os.path.join(tlist, "01_Row.chain")
    _write_typed(os.path.join(trow, "use.str"), "Components/TaskRow.chain")

    ftr = os.path.join(view, "04_Footer.chain")
    _write_typed(os.path.join(ftr, "direction.str"), "horizontal")
    _write_typed(os.path.join(ftr, "gap.u8"), 8)
    _write_typed(
        os.path.join(ftr, "visible_when.dict"),
        {"$gt": [{"$get": "$app/done_count.u16"}, 0]},
    )

    ftr_sp = os.path.join(ftr, "01_Spacer.block")
    _write_typed(os.path.join(ftr_sp, "kind.str"), "spacer")

    clr_btn = os.path.join(ftr, "02_ClearDone.block")
    _write_typed(os.path.join(clr_btn, "kind.str"), "button")
    _write_typed(os.path.join(clr_btn, "text.str"), "Clear Completed ({$app/done_count.u16})")
    _write_typed(os.path.join(clr_btn, "action.str"), "clear_completed")
    _write_typed(os.path.join(clr_btn, "bg.str"), "#332d45")
    _write_typed(os.path.join(clr_btn, "color.str"), "#e0d8f8")
    _write_typed(os.path.join(clr_btn, "radius.u8"), 8)
    _write_typed(os.path.join(clr_btn, "padding_x.u8"), 12)
    _write_typed(os.path.join(clr_btn, "padding_y.u8"), 6)

    # Seed tasks if Items/ doesn't exist yet or reset_items=True
    items_dir = os.path.join(todos_dir, "Items")
    if reset_items or not os.path.isdir(items_dir):
        seed_tasks = [
            ("task_001", "Explore SnappLab/Portfolio/Mouse in Civil Launcher", True),
            ("task_002", "Edit any .bool or .str file live in Inspector", False),
            ("task_003", "Open two Civil Launcher windows to test shared sync", False),
        ]
        for folder_name, title, done in seed_tasks:
            tdir = os.path.join(items_dir, folder_name)
            _write_typed(os.path.join(tdir, "title.str"), title)
            _write_typed(os.path.join(tdir, "done.bool"), done)
            _write_typed(os.path.join(tdir, "created.date"), today)

    _write_typed(os.path.join(todos_dir, "rules.dict"), _build_todos_rules())
    _normalize_existing_bools(items_dir)

    state = StateTree(todos_dir)
    rules = load_rules(todos_dir, state)
    ensure_defaults(rules, state)
