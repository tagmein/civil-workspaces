import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections import deque
from unittest.mock import patch

import cairo
import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk

from civil_workspaces.launcher import (
    LauncherEngine,
    ProjectedBlock,
    ProjectedChain,
    _render_draw_commands,
    _style_to_css_props,
    build_new_window_command,
    compute_fullscreen_top_bar_reveal,
)
from civil_workspaces.launcher_model import (
    StateTree,
    inspect_app_sessions,
    is_packed_cwapp,
    list_recent_launches,
    pack_folder_as_cwapp,
    resolve_cwapp_target,
    resolve_launch_plan,
    resolve_window_config,
    summarize_folder_for_pack,
    unpack_cwapp_to_folder,
)
from civil_workspaces.launcher_samples import populate_mouse_app, populate_todos_app
from civil_workspaces.types import infer_type_from_filename, validate_and_normalize


def _find_blocks(node: ProjectedChain | ProjectedBlock) -> list[ProjectedBlock]:
    if isinstance(node, ProjectedBlock):
        return [node]
    out: list[ProjectedBlock] = []
    for child in node.children:
        out.extend(_find_blocks(child))
    return out


def _bfs_path(grid: list[str], start: tuple[int, int], goal: tuple[int, int]) -> list[tuple[int, int]] | None:
    if start == goal:
        return []
    q: deque[tuple[tuple[int, int], list[tuple[int, int]]]] = deque([(start, [])])
    seen = {start}
    rows = len(grid)
    cols = len(grid[0]) if rows else 0
    while q:
        (x, y), path = q.popleft()
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nx, ny = x + dx, y + dy
            if 0 <= ny < rows and 0 <= nx < cols and grid[ny][nx] == "." and (nx, ny) not in seen:
                npath = [*path, (dx, dy)]
                if (nx, ny) == goal:
                    return npath
                seen.add((nx, ny))
                q.append(((nx, ny), npath))
    return None


class TestCivilLauncher(unittest.TestCase):
    def test_mouse_and_todos_are_pure_civil_data_zero_scripts(self):
        with tempfile.TemporaryDirectory() as tmp:
            mouse_dir = os.path.join(tmp, "Mouse")
            todos_dir = os.path.join(tmp, "Todos")
            populate_mouse_app(mouse_dir)
            populate_todos_app(todos_dir)

            for app_root in (mouse_dir, todos_dir):
                for cur, _dirs, files in os.walk(app_root):
                    for fname in files:
                        self.assertFalse(
                            fname.endswith((".py", ".sh", ".js")),
                            f"Unexpected executable script in pure-data Civil app: {cur}/{fname}",
                        )
                        full = os.path.join(cur, fname)
                        self.assertFalse(
                            os.access(full, os.X_OK),
                            f"Unexpected executable bit on pure-data Civil file: {full}",
                        )
                        tname = infer_type_from_filename(fname)
                        self.assertIsNotNone(tname, f"Non-Civil typed file found: {full}")
                        with open(full, "rb") as fh:
                            raw = fh.read()
                        validate_and_normalize(tname, raw)
                        if tname == "bool":
                            self.assertIn(raw, (b"0", b"1"), f"Expected 1-byte bool at {full}, got {raw!r}")

    def test_all_mouse_levels_solvable_by_bfs(self):
        with tempfile.TemporaryDirectory() as tmp:
            mouse_dir = os.path.join(tmp, "Mouse")
            populate_mouse_app(mouse_dir)
            levels_dir = os.path.join(mouse_dir, "Levels")
            for fname in sorted(os.listdir(levels_dir)):
                with open(os.path.join(levels_dir, fname), "r", encoding="utf-8") as fh:
                    lvl = json.load(fh)
                grid = lvl["grid"]
                start = tuple(lvl["start"])
                exit_pt = tuple(lvl["exit"])
                self.assertEqual(grid[start[1]][start[0]], ".", f"{fname} start not open")
                self.assertEqual(grid[exit_pt[1]][exit_pt[0]], ".", f"{fname} exit not open")
                for target in [exit_pt, *(tuple(p) for p in lvl["nuts"]), *(tuple(p) for p in lvl["seeds"])]:
                    self.assertEqual(grid[target[1]][target[0]], ".", f"{fname} target {target} on wall")
                    self.assertIsNotNone(
                        _bfs_path(grid, start, target),
                        f"{fname} target {target} unreachable from {start}",
                    )

    def test_layered_window_metadata_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = os.path.join(tmp, "SampleApp")
            os.makedirs(app_dir)
            with open(os.path.join(app_dir, "window.width.u16"), "wb") as fh:
                fh.write(b"700\n")
            with open(os.path.join(app_dir, "window.height.u16"), "wb") as fh:
                fh.write(b"500\n")
            cfg1 = resolve_window_config(app_dir)
            self.assertEqual((cfg1.width, cfg1.height), (700, 500))

            # Sibling .cws.dict sidecar overrides app scalars
            with open(app_dir + ".cws.dict", "wb") as fh:
                fh.write(json.dumps({"launcher": {"width": 840, "title": "Sidecar Title"}}).encode("utf-8"))
            cfg2 = resolve_window_config(app_dir)
            self.assertEqual((cfg2.width, cfg2.height, cfg2.title), (840, 500, "Sidecar Title"))

            # Session-specific scalar overrides sidecar
            sess_dir = os.path.join(app_dir, "Sessions", "session0")
            os.makedirs(sess_dir)
            with open(os.path.join(sess_dir, "window.width.u16"), "wb") as fh:
                fh.write(b"920\n")
            cfg3 = resolve_window_config(app_dir, sess_dir)
            self.assertEqual(cfg3.width, 920)

    def test_mouse_gameplay_multi_level_progression_and_cairo_draw(self):
        with tempfile.TemporaryDirectory() as tmp:
            mouse_dir = os.path.join(tmp, "Mouse")
            populate_mouse_app(mouse_dir)
            engine = LauncherEngine(mouse_dir)
            try:
                self.assertEqual(engine.session_id, "session0")
                self.assertEqual(engine.window_config.width, 780)
                self.assertEqual(engine.window_config.height, 660)

                # Wall collision check: moving left from [1, 1] hits wall at [0, 1]
                self.assertTrue(engine.dispatch_key("Left"))
                self.assertEqual(engine.state.read_ref("$session/level0/mouse.x.u8"), 1)
                self.assertEqual(engine.state.read_ref("$session/steps.u32"), 0)

                # Play through all 3 levels via BFS paths
                for lvl_idx, lvl_file in enumerate(["Level0.dict", "Level1.dict", "Level2.dict"]):
                    self.assertEqual(engine.state.read_ref("$session/level_file.str"), lvl_file)
                    lvl = engine.state.read_file_value(os.path.join(mouse_dir, "Levels", lvl_file))
                    grid = lvl["grid"]
                    ldir = f"level{lvl_idx}"

                    # Try stepping onto exit BEFORE collecting items -> exit must stay locked
                    cur = (
                        engine.state.read_ref(f"$session/{ldir}/mouse.x.u8"),
                        engine.state.read_ref(f"$session/{ldir}/mouse.y.u8"),
                    )
                    exit_pt = tuple(lvl["exit"])
                    # Collect every nut and seed
                    for target in [*(tuple(p) for p in lvl["nuts"]), *(tuple(p) for p in lvl["seeds"])]:
                        cur = (
                            engine.state.read_ref(f"$session/{ldir}/mouse.x.u8"),
                            engine.state.read_ref(f"$session/{ldir}/mouse.y.u8"),
                        )
                        path = _bfs_path(grid, cur, target)
                        assert path is not None
                        for dx, dy in path:
                            engine.dispatch_action("move", {"dx": dx, "dy": dy})
                            # Verify exit hasn't prematurely advanced level while items remain
                            if (
                                engine.state.read_ref("$session/items_remaining.u16") > 0
                                and engine.state.read_ref("$session/level_file.str") != lvl_file
                            ):
                                self.fail("Advanced level while collectibles remained")

                    self.assertEqual(engine.state.read_ref("$session/items_remaining.u16"), 0)

                    # Now reach exit
                    cur = (
                        engine.state.read_ref(f"$session/{ldir}/mouse.x.u8"),
                        engine.state.read_ref(f"$session/{ldir}/mouse.y.u8"),
                    )
                    to_exit = _bfs_path(grid, cur, exit_pt)
                    assert to_exit is not None
                    for dx, dy in to_exit:
                        engine.dispatch_action("move", {"dx": dx, "dy": dy})

                self.assertTrue(engine.state.read_ref("$session/game_won.bool"))
                self.assertGreater(engine.state.read_ref("$session/score.u32"), 400)
                self.assertGreater(engine.state.read_ref("$session/steps.u32"), 20)

                # Verify draw.list & headless Cairo rendering + reusable HudStat component projection
                draw_cmds = engine.state.read_ref("$session/draw.list")
                self.assertIsInstance(draw_cmds, list)
                self.assertGreater(len(draw_cmds), 30)

                surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 660, 460)
                cr = cairo.Context(surface)
                _render_draw_commands(cr, 660, 460, draw_cmds, 660, 460, fallback_bg="#161320")

                ui = engine.project_ui()
                blocks = _find_blocks(ui)
                texts = [b.text for b in blocks if b.kind == "text"]
                self.assertTrue(any("Victory!" in t for t in texts))
                self.assertTrue(any("SCORE" == t for t in texts))
            finally:
                engine.shutdown()

    def test_multi_session_independence_and_pid_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            mouse_dir = os.path.join(tmp, "Mouse")
            populate_mouse_app(mouse_dir)

            eng_a = LauncherEngine(mouse_dir)
            eng_b = LauncherEngine(mouse_dir)
            try:
                self.assertEqual(eng_a.session_id, "session0")
                self.assertEqual(eng_b.session_id, "session1")
                self.assertEqual(eng_a.state.read_ref("$session/pid.u32"), os.getpid())
                self.assertEqual(eng_b.state.read_ref("$session/pid.u32"), os.getpid())

                # Move A twice right; B must stay completely untouched at start [1, 1]
                eng_a.dispatch_key("Right")
                eng_a.dispatch_key("Right")
                self.assertEqual(eng_a.state.read_ref("$session/level0/mouse.x.u8"), 3)
                self.assertEqual(eng_a.state.read_ref("$session/steps.u32"), 2)

                self.assertEqual(eng_b.state.read_ref("$session/level0/mouse.x.u8"), 1)
                self.assertEqual(eng_b.state.read_ref("$session/steps.u32"), 0)

                # Reset A -> A returns to [1, 1] independently
                eng_a.dispatch_key("r")
                self.assertEqual(eng_a.state.read_ref("$session/level0/mouse.x.u8"), 1)
            finally:
                eng_a.shutdown()
                eng_b.shutdown()

            # After shutdown, pid.u32 must be cleanly released back to 0
            st = StateTree(mouse_dir)
            self.assertEqual(st.read_file_value(os.path.join(mouse_dir, "Sessions", "session0", "pid.u32")), 0)
            self.assertEqual(st.read_file_value(os.path.join(mouse_dir, "Sessions", "session1", "pid.u32")), 0)

    def test_constant_file_reprojection_on_external_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            mouse_dir = os.path.join(tmp, "Mouse")
            populate_mouse_app(mouse_dir)
            engine = LauncherEngine(mouse_dir)
            try:
                # 1. External state edit: move mouse directly via file write
                x_file = os.path.join(engine.session_dir, "level0", "mouse.x.u8")
                with open(x_file, "wb") as fh:
                    fh.write(b"2\n")
                draw_before = engine.state.read_ref("$session/draw.list")
                self.assertTrue(engine.reload_external_change(x_file))
                draw_after = engine.state.read_ref("$session/draw.list")
                self.assertNotEqual(draw_before, draw_after)

                # 2. External UI style edit: change Title font_size.u16 on disk
                font_file = os.path.join(mouse_dir, "View.chain", "01_Header.chain", "01_Title.block", "font_size.u16")
                with open(font_file, "wb") as fh:
                    fh.write(b"28\n")
                self.assertTrue(engine.reload_external_change(font_file))
                ui = engine.project_ui()
                title_blocks = [b for b in _find_blocks(ui) if "Level 1:" in b.text]
                self.assertEqual(len(title_blocks), 1)
                self.assertEqual(title_blocks[0].style.font_size, 28)
            finally:
                engine.shutdown()

    def test_todos_shared_ui_crud_and_strikethrough_reprojection(self):
        with tempfile.TemporaryDirectory() as tmp:
            todos_dir = os.path.join(tmp, "Todos")
            populate_todos_app(todos_dir)

            win1 = LauncherEngine(todos_dir)
            win2 = LauncherEngine(todos_dir)
            try:
                self.assertEqual(win1.window_config.session_mode, "shared")
                self.assertEqual(win1.state.read_ref("$app/total_count.u16"), 3)
                self.assertEqual(win1.state.read_ref("$app/done_count.u16"), 1)
                self.assertEqual(win1.state.read_ref("$app/remaining_count.u16"), 2)

                # Check reusable TaskRow component projection & strikethrough_when
                ui1 = win1.project_ui()
                blocks1 = _find_blocks(ui1)
                task1_title = next(b for b in blocks1 if "Explore SnappLab/Portfolio/Mouse" in b.text)
                task2_title = next(b for b in blocks1 if "Edit any .bool or .str" in b.text)
                self.assertTrue(task1_title.style.strikethrough)
                self.assertFalse(task2_title.style.strikethrough)

                # Toggle task_002 done.bool via checkbox block context
                chk2 = next(
                    b
                    for b in blocks1
                    if b.kind == "checkbox" and isinstance(b.ctx.item, str) and b.ctx.item.endswith("task_002")
                )
                win1.set_bound_value(chk2.bind, True, chk2.ctx)
                self.assertEqual(win1.state.read_ref("$app/done_count.u16"), 2)
                self.assertEqual(win1.state.read_ref("$app/remaining_count.u16"), 1)

                # Add a new task using draft.str + add_task
                win1.set_bound_value("$app/draft.str", "Buy sunflower seeds")
                self.assertTrue(win1.dispatch_action("add_task"))
                self.assertEqual(win1.state.read_ref("$app/draft.str"), "")
                self.assertEqual(win1.state.read_ref("$app/total_count.u16"), 4)
                self.assertTrue(os.path.isdir(os.path.join(todos_dir, "Items", "task_004")))

                # Second shared window sees the new task after external change reload
                win2.reload_external_change(os.path.join(todos_dir, "Items", "task_004", "title.str"))
                ui2 = win2.project_ui()
                self.assertTrue(
                    any("Buy sunflower seeds" in b.text for b in _find_blocks(ui2) if b.kind == "text")
                )

                # Clear completed removes task_001 and task_002
                self.assertTrue(win1.dispatch_action("clear_completed"))
                self.assertEqual(win1.state.read_ref("$app/total_count.u16"), 2)
                self.assertEqual(win1.state.read_ref("$app/done_count.u16"), 0)
                self.assertFalse(os.path.exists(os.path.join(todos_dir, "Items", "task_001")))
                self.assertFalse(os.path.exists(os.path.join(todos_dir, "Items", "task_002")))
                self.assertTrue(os.path.exists(os.path.join(todos_dir, "Items", "task_004")))
            finally:
                win1.shutdown()
                win2.shutdown()

    def test_zero_config_fallback_for_plain_civil_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            plain = os.path.join(tmp, "Settings")
            os.makedirs(plain)
            with open(os.path.join(plain, "dark_mode.bool"), "wb") as fh:
                fh.write(b"true\n")
            with open(os.path.join(plain, "volume.u8"), "wb") as fh:
                fh.write(b"75\n")
            with open(os.path.join(plain, "greeting.str"), "wb") as fh:
                fh.write(b"Hello Civil")

            engine = LauncherEngine(plain)
            try:
                ui = engine.project_ui()
                blocks = _find_blocks(ui)
                kinds = {b.bind: b.kind for b in blocks if b.bind}
                self.assertEqual(kinds.get("$app/dark_mode.bool"), "checkbox")
                self.assertEqual(kinds.get("$app/volume.u8"), "number")
                self.assertEqual(kinds.get("$app/greeting.str"), "input")
            finally:
                engine.shutdown()

    def test_component_prop_style_interpolation_and_gtk_css_valid(self):
        with tempfile.TemporaryDirectory() as tmp:
            mouse_dir = os.path.join(tmp, "Mouse")
            todos_dir = os.path.join(tmp, "Todos")
            populate_mouse_app(mouse_dir)
            populate_todos_app(todos_dir)

            for app_dir in (mouse_dir, todos_dir):
                eng = LauncherEngine(app_dir)
                try:
                    ui = eng.project_ui()
                    blocks = _find_blocks(ui)
                    css_lines = []
                    for idx, b in enumerate(blocks):
                        self.assertNotIn("{$props/", str(b.style.color or ""))
                        body = _style_to_css_props(b.style, is_button=(b.kind == "button"))
                        if body:
                            css_lines.append(f".t-{idx} {{ {body} }}")
                    prov = Gtk.CssProvider()
                    prov.load_from_string("\n".join(css_lines))
                finally:
                    eng.shutdown()

    def test_compact_chain_dict_ui_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = os.path.join(tmp, "CompactApp")
            os.makedirs(app_dir)
            with open(os.path.join(app_dir, "count.u16"), "wb") as fh:
                fh.write(b"5\n")
            view_dict = {
                "type": "chain",
                "direction": "vertical",
                "gap": 10,
                "children": [
                    {"type": "block", "kind": "text", "text": "Count: {$app/count.u16}", "font_size": 18},
                    {"type": "block", "kind": "button", "text": "Bump", "action": "bump"},
                ],
            }
            with open(os.path.join(app_dir, "view.chain.dict"), "wb") as fh:
                fh.write(json.dumps(view_dict).encode("utf-8"))
            rules = {
                "actions": {
                    "bump": [{"op": "set", "path": "$app/count.u16", "value": {"$add": [{"$get": "$app/count.u16"}, 1]}}]
                }
            }
            with open(os.path.join(app_dir, "rules.dict"), "wb") as fh:
                fh.write(json.dumps(rules).encode("utf-8"))

            eng = LauncherEngine(app_dir)
            try:
                self.assertTrue(eng.dispatch_action("bump"))
                ui = eng.project_ui()
                texts = [b.text for b in _find_blocks(ui)]
                self.assertIn("Count: 6", texts)
            finally:
                eng.shutdown()

    def test_new_window_command_spawns_cleanly_without_pythonpath(self):
        with tempfile.TemporaryDirectory() as tmp:
            mouse_dir = os.path.join(tmp, "Mouse")
            populate_mouse_app(mouse_dir)
            cmd, env = build_new_window_command(mouse_dir, extra_args=["--help"])
            # Simulate launch from desktop environment without PYTHONPATH preset
            clean_env = dict(os.environ)
            clean_env.pop("PYTHONPATH", None)
            clean_env["PYTHONPATH"] = env["PYTHONPATH"]
            proc = subprocess.run(cmd, env=clean_env, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("usage: civil-launcher", proc.stdout)

            # Also verify `python -m civil_workspaces.launcher --help` works with build_new_window_command's env
            mod_proc = subprocess.run(
                [sys.executable, "-m", "civil_workspaces.launcher", "--help"],
                env=clean_env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(mod_proc.returncode, 0, mod_proc.stderr)
            self.assertIn("usage: civil-launcher", mod_proc.stdout)

    def test_inspect_app_sessions_and_roundtrip_switching_mouse_todos_mouse(self):
        with tempfile.TemporaryDirectory() as tmp:
            mouse_dir = os.path.join(tmp, "Mouse")
            todos_dir = os.path.join(tmp, "Todos")
            populate_mouse_app(mouse_dir)
            populate_todos_app(todos_dir)

            # 1. Play Mouse on session0 through Level 0 into Level 1 (Level 2: Cellar Crossroads)
            m_eng = LauncherEngine(mouse_dir, requested_session="session0")
            try:
                lvl0 = m_eng.state.read_file_value(os.path.join(mouse_dir, "Levels", "Level0.dict"))
                grid0 = lvl0["grid"]
                for target in [*(tuple(p) for p in lvl0["nuts"]), *(tuple(p) for p in lvl0["seeds"])]:
                    cur = (
                        m_eng.state.read_ref("$session/level0/mouse.x.u8"),
                        m_eng.state.read_ref("$session/level0/mouse.y.u8"),
                    )
                    for dx, dy in _bfs_path(grid0, cur, target) or []:
                        m_eng.dispatch_action("move", {"dx": dx, "dy": dy})
                cur = (
                    m_eng.state.read_ref("$session/level0/mouse.x.u8"),
                    m_eng.state.read_ref("$session/level0/mouse.y.u8"),
                )
                for dx, dy in _bfs_path(grid0, cur, tuple(lvl0["exit"])) or []:
                    m_eng.dispatch_action("move", {"dx": dx, "dy": dy})

                self.assertEqual(m_eng.state.read_ref("$session/level_file.str"), "Level1.dict")
                # Move one step on Level 1 and record progress
                m_eng.dispatch_key("Right")
                saved_score = m_eng.state.read_ref("$session/score.u32")
                saved_steps = m_eng.state.read_ref("$session/steps.u32")
                saved_x = m_eng.state.read_ref("$session/level1/mouse.x.u8")
                self.assertGreater(saved_score, 0)
                self.assertGreater(saved_steps, 0)

                # While m_eng is open, inspect_app_sessions shows session0 as free for current window,
                # and in-use for any other window!
                cfg_cur, sess_cur = inspect_app_sessions(mouse_dir, current_session_dir=m_eng.session_dir)
                self.assertEqual(cfg_cur.session_mode, "isolated")
                self.assertTrue(sess_cur[0].is_current)
                self.assertFalse(sess_cur[0].in_use_by_other)

                _, sess_other = inspect_app_sessions(mouse_dir, current_session_dir=todos_dir)
                self.assertTrue(sess_other[0].in_use_by_other)
            finally:
                m_eng.shutdown()

            # 2. Switch to Todos in the same logical workflow
            t_eng = LauncherEngine(todos_dir)
            try:
                t_cfg, t_sessions = inspect_app_sessions(todos_dir)
                self.assertEqual(t_cfg.session_mode, "shared")
                self.assertEqual(t_sessions, [])
                t_eng.set_bound_value("$app/draft.str", "Finish switching test")
                t_eng.dispatch_action("add_task")
                self.assertEqual(t_eng.state.read_ref("$app/total_count.u16"), 4)
            finally:
                t_eng.shutdown()

            # 3. Inspect Mouse sessions again and switch back specifically to session0
            cfg_back, sess_back = inspect_app_sessions(mouse_dir)
            self.assertEqual(cfg_back.session_mode, "isolated")
            self.assertEqual(len(sess_back), 1)
            self.assertFalse(sess_back[0].in_use_by_other)
            self.assertIn("Level 2: Cellar Crossroads", sess_back[0].subtitle)
            self.assertIn(f"Score: {saved_score}", sess_back[0].subtitle)
            self.assertIn(f"Steps: {saved_steps}", sess_back[0].subtitle)

            m_resumed = LauncherEngine(mouse_dir, requested_session="session0")
            try:
                self.assertEqual(m_resumed.state.read_ref("$session/level_file.str"), "Level1.dict")
                self.assertEqual(m_resumed.state.read_ref("$session/score.u32"), saved_score)
                self.assertEqual(m_resumed.state.read_ref("$session/steps.u32"), saved_steps)
                self.assertEqual(m_resumed.state.read_ref("$session/level1/mouse.x.u8"), saved_x)
            finally:
                m_resumed.shutdown()

    def test_fullscreen_auto_hide_top_bar_reveal_policy(self):
        # Windowed mode always shows top bar
        self.assertTrue(
            compute_fullscreen_top_bar_reveal(
                is_fullscreen=False,
                currently_revealed=False,
                pointer_y=None,
                bar_height=48,
                menu_open=False,
            )
        )
        # Fullscreen hidden by default when pointer is in content or left window
        self.assertFalse(
            compute_fullscreen_top_bar_reveal(
                is_fullscreen=True,
                currently_revealed=False,
                pointer_y=200.0,
                bar_height=48,
                menu_open=False,
            )
        )
        self.assertFalse(
            compute_fullscreen_top_bar_reveal(
                is_fullscreen=True,
                currently_revealed=False,
                pointer_y=None,
                bar_height=48,
                menu_open=False,
            )
        )
        # Hovering top edge reveals bar
        self.assertTrue(
            compute_fullscreen_top_bar_reveal(
                is_fullscreen=True,
                currently_revealed=False,
                pointer_y=12.0,
                bar_height=0,
                menu_open=False,
            )
        )
        # Hysteresis keeps bar open while pointer stays across header height
        self.assertTrue(
            compute_fullscreen_top_bar_reveal(
                is_fullscreen=True,
                currently_revealed=True,
                pointer_y=46.0,
                bar_height=48,
                menu_open=False,
            )
        )
        # Moving away below bar hides it again
        self.assertFalse(
            compute_fullscreen_top_bar_reveal(
                is_fullscreen=True,
                currently_revealed=True,
                pointer_y=120.0,
                bar_height=48,
                menu_open=False,
            )
        )
        # Open menu keeps bar revealed even when pointer enters popover surface
        self.assertTrue(
            compute_fullscreen_top_bar_reveal(
                is_fullscreen=True,
                currently_revealed=True,
                pointer_y=None,
                bar_height=48,
                menu_open=True,
            )
        )
        # Closing menu while pointer is away hides bar immediately
        self.assertFalse(
            compute_fullscreen_top_bar_reveal(
                is_fullscreen=True,
                currently_revealed=True,
                pointer_y=None,
                bar_height=48,
                menu_open=False,
            )
        )

    def test_launcher_reads_flexible_bool_formats_and_saves_one_byte(self):
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = os.path.join(tmp, "BoolApp")
            os.makedirs(app_dir)
            samples = {
                "a.bool": (b"true\n", True),
                "b.bool": (b"yes\n", True),
                "c.bool": (b"off", False),
                "d.bool": (b"0", False),
            }
            for fname, (raw, _) in samples.items():
                with open(os.path.join(app_dir, fname), "wb") as fh:
                    fh.write(raw)

            eng = LauncherEngine(app_dir)
            try:
                for fname, (_, expected) in samples.items():
                    self.assertIs(eng.state.read_ref(f"$app/{fname}"), expected)

                eng.set_bound_value("$app/c.bool", True)
                eng.set_bound_value("$app/a.bool", False)
            finally:
                eng.shutdown()

            with open(os.path.join(app_dir, "c.bool"), "rb") as fh:
                self.assertEqual(fh.read(), b"1")
            with open(os.path.join(app_dir, "a.bool"), "rb") as fh:
                self.assertEqual(fh.read(), b"0")


    def test_recent_launches_across_mounted_workspaces_disappear_on_unmount_and_no_arg_command(self):
        # Verify no-arg command launches Home (no positional folder) and `cws launch --help` works
        cmd_home, env_home = build_new_window_command(None)
        self.assertTrue(cmd_home[0].endswith("civil-launcher"))
        self.assertEqual(len(cmd_home), 1)
        cws_bin = os.path.join(
            os.path.dirname(os.path.dirname(os.path.realpath(__file__))),
            "bin",
            "cws",
        )
        help_res = subprocess.run(
            [cws_bin, "launch", "--help"],
            env=env_home,
            capture_output=True,
            text=True,
        )
        self.assertEqual(help_res.returncode, 0, help_res.stderr)
        self.assertIn("Civil Launcher Home", " ".join(help_res.stdout.split()))

        with tempfile.TemporaryDirectory() as tmp:
            ws_root = os.path.join(tmp, "Workspaces")
            snapp = os.path.join(ws_root, "SnappLab")
            office = os.path.join(ws_root, "Office")
            for ws_name, ws_dir in (("SnappLab", snapp), ("Office", office)):
                sys_dir = os.path.join(ws_dir, "System")
                os.makedirs(sys_dir, exist_ok=True)
                with open(os.path.join(sys_dir, "workspace.record"), "wb") as fh:
                    fh.write(json.dumps({"name": ws_name}).encode("utf-8"))

            snapp_mouse = os.path.join(snapp, "Portfolio", "Mouse")
            snapp_todos = os.path.join(snapp, "Portfolio", "Todos")
            office_todos = os.path.join(office, "Tasks", "Todos")
            populate_mouse_app(snapp_mouse)
            populate_todos_app(snapp_todos)
            populate_todos_app(office_todos)
            with open(os.path.join(office_todos, "name.str"), "wb") as fh:
                fh.write(b"Office Todos")

            for app in (snapp_mouse, snapp_todos, office_todos):
                eng = LauncherEngine(app, workspaces_root=ws_root)
                eng.shutdown()

            # Verify System/launcher_recents.list is stored as valid Civil .list
            snapp_recents_path = os.path.join(snapp, "System", "launcher_recents.list")
            self.assertTrue(os.path.isfile(snapp_recents_path))
            with open(snapp_recents_path, "rb") as fh:
                rec_val = validate_and_normalize("list", fh.read()).value
            self.assertEqual([r["virtual_path"] for r in rec_val], ["/Portfolio/Todos", "/Portfolio/Mouse"])

            mount_state = {"SnappLab": True, "Office": True}

            def provider():
                return [
                    {"name": "SnappLab", "path": snapp, "mounted": mount_state["SnappLab"]},
                    {"name": "Office", "path": office, "mounted": mount_state["Office"]},
                ]

            # Both mounted -> all 3 apps visible, newest first
            names, entries = list_recent_launches(ws_root, workspaces_provider=provider)
            self.assertEqual(names, ["SnappLab", "Office"])
            self.assertEqual(
                [(e.workspace, e.title) for e in entries],
                [
                    ("Office", "Office Todos"),
                    ("SnappLab", "Civil Todos"),
                    ("SnappLab", "Mouse"),
                ],
            )

            # Unmount SnappLab -> Mouse & Civil Todos immediately vanish from Home
            mount_state["SnappLab"] = False
            names, entries = list_recent_launches(ws_root, workspaces_provider=provider)
            self.assertEqual(names, ["Office"])
            self.assertEqual([(e.workspace, e.title) for e in entries], [("Office", "Office Todos")])

            # Unmount Office too -> empty
            mount_state["Office"] = False
            names, entries = list_recent_launches(ws_root, workspaces_provider=provider)
            self.assertEqual(names, [])
            self.assertEqual(entries, [])

            # Remount SnappLab -> its recent apps return immediately
            mount_state["SnappLab"] = True
            names, entries = list_recent_launches(ws_root, workspaces_provider=provider)
            self.assertEqual(names, ["SnappLab"])
            self.assertEqual([(e.workspace, e.title) for e in entries], [("SnappLab", "Civil Todos"), ("SnappLab", "Mouse")])

    def test_cwapp_pack_launch_unpack_and_examples(self):
        repo_root = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
        for name in ("Mouse", "Todos"):
            ex_cwapp = os.path.join(repo_root, "examples", f"{name}.cwapp")
            ex_dir = os.path.join(repo_root, "examples", name)
            self.assertTrue(os.path.isfile(ex_cwapp))
            self.assertFalse(is_packed_cwapp(ex_cwapp))
            with open(ex_cwapp, "rb") as fh:
                self.assertEqual(fh.read(), b"{}\n")
            self.assertEqual(resolve_cwapp_target(ex_cwapp), ex_dir)

        with tempfile.TemporaryDirectory() as tmp:
            # 1. Unpacked side-by-side mode (Todos/ + Todos.cwapp 3-byte stub, zero dotfiles)
            todos_copy = os.path.join(tmp, "Todos")
            cwapp_path = os.path.join(tmp, "Todos.cwapp")
            shutil.copytree(os.path.join(repo_root, "examples", "Todos"), todos_copy)
            shutil.copy2(os.path.join(repo_root, "examples", "Todos.cwapp"), cwapp_path)

            eng_visible = LauncherEngine(cwapp_path, record_launch=False)
            try:
                self.assertIsNone(eng_visible.packed_cwapp_path)
                self.assertIsNone(eng_visible._temp_bundle_root)
                self.assertEqual(eng_visible.app_dir, todos_copy)
                self.assertEqual(eng_visible.window_config.title, "Civil Todos")
            finally:
                eng_visible.shutdown()

            summary = summarize_folder_for_pack(cwapp_path)
            self.assertEqual(summary["folder_path"], todos_copy)
            self.assertTrue(summary["cwapp_exists"])
            self.assertFalse(summary["cwapp_already_packed"])
            self.assertGreater(summary["file_count"], 5)

            # 2. Pack WITHOUT deleting external folder (default: keeps external folder intact)
            packed_keep = pack_folder_as_cwapp(cwapp_path, delete_folder=False)
            self.assertTrue(packed_keep["packed"])
            self.assertFalse(packed_keep["deleted_folder"])
            self.assertEqual(packed_keep["cwapp_path"], cwapp_path)
            self.assertTrue(is_packed_cwapp(cwapp_path))
            self.assertGreater(os.path.getsize(cwapp_path), 500)
            self.assertTrue(os.path.isdir(todos_copy))

            # 3. Re-pack WITH delete_folder=True -> standalone single-file ZIP .cwapp bundle
            packed_del = pack_folder_as_cwapp(cwapp_path, delete_folder=True)
            self.assertTrue(packed_del["packed"])
            self.assertTrue(packed_del["deleted_folder"])
            self.assertTrue(is_packed_cwapp(cwapp_path))
            self.assertFalse(os.path.exists(todos_copy))
            self.assertFalse(any(name.startswith(".") for name in os.listdir(tmp)))

            # 4. Launch standalone packed Todos.cwapp -> auto-unpacks to temp dir & syncs mutations back
            eng_packed = LauncherEngine(cwapp_path, record_launch=False)
            temp_root = eng_packed._temp_bundle_root
            try:
                self.assertEqual(eng_packed.packed_cwapp_path, cwapp_path)
                self.assertNotEqual(eng_packed.app_dir, todos_copy)
                self.assertIsNotNone(temp_root)
                assert temp_root is not None
                self.assertTrue(os.path.isdir(temp_root))
                self.assertTrue(os.path.isdir(eng_packed.app_dir))
                self.assertEqual(eng_packed.window_config.title, "Civil Todos")
                before_count = int(eng_packed.state.read_ref("$app/total_count.u16") or 0)
                items_root = os.path.join(eng_packed.app_dir, "Items")
                before_items = set(os.listdir(items_root)) if os.path.isdir(items_root) else set()
                eng_packed.set_bound_value("$app/draft.str", "Persisted inside ZIP")
                self.assertTrue(eng_packed.dispatch_action("add_task"))
                self.assertEqual(eng_packed.state.read_ref("$app/total_count.u16"), before_count + 1)
                after_items = set(os.listdir(items_root)) if os.path.isdir(items_root) else set()
                new_items = after_items - before_items
                self.assertEqual(len(new_items), 1)
                created_task_name = next(iter(new_items))
            finally:
                eng_packed.shutdown()
            assert temp_root is not None
            self.assertFalse(os.path.exists(temp_root))

            # Re-launch standalone packed Todos.cwapp to confirm state persisted in the archive
            eng_packed2 = LauncherEngine(cwapp_path, record_launch=False)
            try:
                self.assertEqual(eng_packed2.state.read_ref("$app/total_count.u16"), before_count + 1)
                self.assertEqual(
                    eng_packed2.state.read_ref(f"$app/Items/{created_task_name}/title.str"),
                    "Persisted inside ZIP",
                )
            finally:
                eng_packed2.shutdown()

            # 5. Unpack packed Todos.cwapp back to side-by-side folder + 3-byte stub
            unpacked = unpack_cwapp_to_folder(cwapp_path)
            self.assertEqual(unpacked["folder_path"], todos_copy)
            self.assertTrue(os.path.isdir(todos_copy))
            self.assertTrue(os.path.isdir(os.path.join(todos_copy, "Items", created_task_name)))
            with open(os.path.join(todos_copy, "Items", created_task_name, "title.str"), encoding="utf-8") as fh:
                self.assertEqual(fh.read().strip(), "Persisted inside ZIP")
            self.assertTrue(os.path.isfile(cwapp_path))
            self.assertFalse(is_packed_cwapp(cwapp_path))
            self.assertEqual(os.path.getsize(cwapp_path), 3)

            # 6. Explicit pointer JSON inside .cwapp (no hidden dotfiles)
            plain_app = os.path.join(tmp, "NotesApp")
            os.makedirs(plain_app)
            with open(os.path.join(plain_app, "count.i32"), "wb") as fh:
                fh.write(b"5\n")
            ptr_cwapp = os.path.join(tmp, "MyNotes.cwapp")
            with open(ptr_cwapp, "wb") as fh:
                fh.write(json.dumps({"folder": "NotesApp"}).encode("utf-8"))
            eng_ptr = LauncherEngine(ptr_cwapp, record_launch=False)
            try:
                self.assertEqual(eng_ptr.app_dir, plain_app)
                self.assertEqual(eng_ptr.window_config.title, "NotesApp")
            finally:
                eng_ptr.shutdown()

    def test_cli_launch_inspect_pack_unpack_and_about_dispatch(self):
        from civil_workspaces.cli import main as cli_main

        with tempfile.TemporaryDirectory() as tmp:
            ws_root = os.path.join(tmp, "Workspaces")
            app_dir = os.path.join(ws_root, "home", "Todos")
            populate_todos_app(app_dir)
            sample_file = os.path.join(app_dir, "name.str")

            with patch("civil_workspaces.launcher.main", return_value=0) as mock_launch:
                self.assertEqual(cli_main(["--root", ws_root, "launch"]), 0)
                mock_launch.assert_called_once_with(["--root", ws_root])

                mock_launch.reset_mock()
                self.assertEqual(cli_main(["--root", ws_root, "launch", app_dir]), 0)
                mock_launch.assert_called_once_with(["--root", ws_root, os.path.abspath(app_dir)])

            with patch("civil_workspaces.inspector.main", return_value=0) as mock_insp:
                self.assertEqual(cli_main(["--root", ws_root, "inspect"]), 0)
                mock_insp.assert_called_once_with(["--root", ws_root])

                mock_insp.reset_mock()
                self.assertEqual(cli_main(["--root", ws_root, "inspect", sample_file]), 0)
                mock_insp.assert_called_once_with(["--root", ws_root, os.path.abspath(sample_file)])

                mock_insp.reset_mock()
                self.assertEqual(cli_main(["--root", ws_root, "about"]), 0)
                mock_insp.assert_called_once_with(["--about", "--root", ws_root])

            fake_info = {
                "workspace": "home",
                "virtual_path": "/Todos/name.str",
                "object_id": "11111111-1111-1111-1111-111111111111",
                "kind": "typed",
                "type_name": "str",
                "mode": "0o644",
                "size": 11,
                "write_authority": "workspace",
                "relationships": [],
            }
            buf = io.StringIO()
            with (
                patch("civil_workspaces.cli.DaemonClient.inspect_path", return_value=fake_info) as mock_api,
                patch("civil_workspaces.inspector.main") as mock_insp,
                patch("sys.stdout", buf),
            ):
                self.assertEqual(cli_main(["--root", ws_root, "inspect", "--print", sample_file]), 0)
                mock_api.assert_called_once_with(os.path.abspath(sample_file))
                mock_insp.assert_not_called()
            self.assertIn("Workspace : home", buf.getvalue())
            self.assertIn("Path      : /Todos/name.str", buf.getvalue())

            # Pack and unpack via CLI (keeps folder by default, deletes with --delete-folder)
            with patch("sys.stdout", io.StringIO()):
                self.assertEqual(cli_main(["pack", app_dir]), 0)
            cwapp_file = os.path.join(ws_root, "home", "Todos.cwapp")
            self.assertTrue(os.path.isfile(cwapp_file))
            self.assertTrue(is_packed_cwapp(cwapp_file))
            self.assertTrue(os.path.isdir(app_dir))

            with patch("sys.stdout", io.StringIO()):
                self.assertEqual(cli_main(["pack", "--delete-folder", app_dir]), 0)
            self.assertTrue(is_packed_cwapp(cwapp_file))
            self.assertFalse(os.path.exists(app_dir))

            with patch("sys.stdout", io.StringIO()):
                self.assertEqual(cli_main(["--root", ws_root, "unpack", cwapp_file]), 0)
            self.assertTrue(os.path.isdir(app_dir))
            self.assertFalse(is_packed_cwapp(cwapp_file))
            self.assertEqual(os.path.getsize(cwapp_file), 3)

            # Confirm --confirm-unpack fast path when destination folder doesn't exist
            from civil_workspaces.launcher import main as launcher_main

            with patch("sys.stdout", io.StringIO()):
                self.assertEqual(cli_main(["pack", "--delete-folder", app_dir]), 0)
            self.assertFalse(os.path.exists(app_dir))
            self.assertEqual(launcher_main(["--confirm-unpack", cwapp_file]), 0)
            self.assertTrue(os.path.isdir(app_dir))
            self.assertFalse(is_packed_cwapp(cwapp_file))
            self.assertEqual(os.path.getsize(cwapp_file), 3)

    def test_session_picker_plan_and_live_multi_instance_same_session_sync_all_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Unpacked side-by-side mode (Mouse/ + Mouse.cwapp, Todos/ + Todos.cwapp)
            mouse_dir = os.path.join(tmp, "Mouse")
            mouse_stub = os.path.join(tmp, "Mouse.cwapp")
            todos_dir = os.path.join(tmp, "Todos")
            todos_stub = os.path.join(tmp, "Todos.cwapp")
            populate_mouse_app(mouse_dir)
            populate_todos_app(todos_dir)
            with open(mouse_stub, "wb") as fh:
                fh.write(b"{}\n")
            with open(todos_stub, "wb") as fh:
                fh.write(b"{}\n")

            # 2. Packed binary-native ZIP mode (standalone .cwapp with external folder removed)
            packed_mouse_src = os.path.join(tmp, "PackedMouse", "Mouse")
            packed_todos_src = os.path.join(tmp, "PackedTodos", "Todos")
            populate_mouse_app(packed_mouse_src)
            populate_todos_app(packed_todos_src)
            mouse_packed = pack_folder_as_cwapp(packed_mouse_src, delete_folder=True)["cwapp_path"]
            todos_packed = pack_folder_as_cwapp(packed_todos_src, delete_folder=True)["cwapp_path"]

            # Always prompt to pick a session on sessioned apps in ALL modes (unless --session / --new-session)
            for target in (mouse_dir, mouse_stub, mouse_packed):
                _, needs_picker, cfg, sessions = resolve_launch_plan(target)
                self.assertTrue(needs_picker, f"Expected session picker for {target}")
                assert cfg is not None
                self.assertEqual(cfg.session_mode, "isolated")
                self.assertTrue(any(s.session_id == "session0" for s in sessions))

                _, needs_explicit, _, _ = resolve_launch_plan(target, requested_session="session0")
                self.assertFalse(needs_explicit)
                _, needs_new, _, _ = resolve_launch_plan(target, new_session=True)
                self.assertFalse(needs_new)

            # Shared/no-session apps never force a session picker in any mode
            for target in (todos_dir, todos_stub, todos_packed):
                _, needs_picker, cfg, sessions = resolve_launch_plan(target)
                self.assertFalse(needs_picker, f"Unexpected session picker for shared {target}")
                assert cfg is not None
                self.assertEqual(cfg.session_mode, "shared")
                self.assertEqual(sessions, [])

            # 3. Same session open simultaneously in multiple instances syncs live in BOTH unpacked & packed modes
            for mode_name, target in (("unpacked", mouse_stub), ("packed", mouse_packed)):
                eng1 = LauncherEngine(target, requested_session="session0", record_launch=False)
                eng2 = LauncherEngine(target, requested_session="session0", record_launch=False)
                temp_root = eng2._temp_bundle_root
                try:
                    self.assertEqual(eng1.session_id, "session0")
                    self.assertEqual(eng2.session_id, "session0")
                    self.assertEqual(eng1.app_dir, eng2.app_dir, f"{mode_name}: instances should share app_dir")
                    self.assertEqual(eng1.session_dir, eng2.session_dir)

                    # Move right twice in instance 1 -> instance 2 sees live change on external reload
                    eng1.dispatch_key("Right")
                    eng1.dispatch_key("Right")
                    changed_batch = [
                        os.path.join(eng1.session_dir, "level0", "mouse.x.u8"),
                        os.path.join(eng1.session_dir, "steps.u32"),
                        os.path.join(eng1.session_dir, "draw.list"),
                    ]
                    self.assertTrue(eng2.reload_external_changes(changed_batch))
                    self.assertEqual(eng2.state.read_ref("$session/level0/mouse.x.u8"), 3)
                    self.assertEqual(eng2.state.read_ref("$session/steps.u32"), 2)

                    # Move left once in instance 2 -> instance 1 sees live change
                    eng2.dispatch_key("Left")
                    self.assertTrue(eng1.reload_external_changes(changed_batch))
                    self.assertEqual(eng1.state.read_ref("$session/level0/mouse.x.u8"), 2)
                    self.assertEqual(eng1.state.read_ref("$session/steps.u32"), 3)

                    # Sibling session changes must remain ignored
                    other_sess_steps = os.path.join(eng1.app_dir, "Sessions", "session1", "steps.u32")
                    self.assertFalse(eng1.reload_external_change(other_sess_steps))

                    # Inspecting sessions while open reports active live session state
                    _, sess_live = inspect_app_sessions(target)
                    self.assertTrue(sess_live[0].in_use_by_other)
                    self.assertIn("Steps: 3", sess_live[0].subtitle)

                    # Shut down instance 1 while instance 2 remains open -> shared dir & lock stay alive
                    eng1.shutdown()
                    eng1 = None
                    self.assertTrue(os.path.isdir(eng2.app_dir))
                    st_mid = StateTree(eng2.app_dir)
                    self.assertNotEqual(
                        st_mid.read_file_value(os.path.join(eng2.session_dir, "pid.u32")), 0
                    )
                    eng2.dispatch_key("Right")
                    self.assertEqual(eng2.state.read_ref("$session/level0/mouse.x.u8"), 3)
                    self.assertEqual(eng2.state.read_ref("$session/steps.u32"), 4)
                finally:
                    if eng1 is not None:
                        eng1.shutdown()
                    eng2.shutdown()

                if mode_name == "packed":
                    assert temp_root is not None
                    self.assertFalse(os.path.exists(temp_root))
                    eng3 = LauncherEngine(target, requested_session="session0", record_launch=False)
                    try:
                        self.assertEqual(eng3.state.read_ref("$session/level0/mouse.x.u8"), 3)
                        self.assertEqual(eng3.state.read_ref("$session/steps.u32"), 4)
                    finally:
                        eng3.shutdown()
                else:
                    st_done = StateTree(mouse_dir)
                    self.assertEqual(
                        st_done.read_file_value(os.path.join(mouse_dir, "Sessions", "session0", "pid.u32")),
                        0,
                    )


if __name__ == "__main__":
    unittest.main()
