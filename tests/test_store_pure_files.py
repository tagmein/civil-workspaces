import json
import os
import tempfile
import unittest

from civil_workspaces.backing import BackingDir
from civil_workspaces.store import (
    CONFLICTS_DIR,
    HISTORY_LIST_PATH,
    INODES_DICT_PATH,
    NEXT_INO_PATH,
    OBJECTS_DICT_PATH,
    PATHS_DICT_PATH,
    RELATIONSHIPS_LIST_PATH,
    WORKSPACE_RECORD_PATH,
    WorkspaceStore,
)


class TestPureFileStore(unittest.TestCase):
    def test_zero_sqlite_in_codebase(self):
        src_root = os.path.join(
            os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "src"
        )
        for root, _dirs, files in os.walk(src_root):
            for fname in files:
                if fname.endswith(".py"):
                    with open(os.path.join(root, fname), encoding="utf-8") as fh:
                        text = fh.read()
                    self.assertNotIn("import sqlite3", text, f"Found sqlite3 in {fname}")
                    self.assertNotIn("from sqlite3", text, f"Found sqlite3 in {fname}")

    def test_all_metadata_in_civil_files_and_offline_reconciliation(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws_dir = os.path.join(tmp, "home")
            os.makedirs(ws_dir)
            backing = BackingDir(ws_dir)
            try:
                store = WorkspaceStore("home", backing)
                # Write a typed user file
                backing.write_atomic("/Desktop/Constants/four.i32", b"4\n")
                st = backing.lstat("/Desktop/Constants/four.i32")
                obj = store.register_object(
                    "/Desktop/Constants/four.i32",
                    kind="typed",
                    type_name="i32",
                    mode=st.st_mode,
                    content_sha256="dummy",
                )
                store.update_object_content_meta(obj["object_id"], raw_bytes=b"4\n", parsed_value=4)
                oid = obj["object_id"]

                # Confirm all metadata files exist strictly inside ws_dir/System/ in Civil formats
                for p in (
                    WORKSPACE_RECORD_PATH,
                    OBJECTS_DICT_PATH,
                    PATHS_DICT_PATH,
                    INODES_DICT_PATH,
                    NEXT_INO_PATH,
                    RELATIONSHIPS_LIST_PATH,
                    HISTORY_LIST_PATH,
                ):
                    self.assertTrue(backing.exists(p), f"Missing {p}")
                self.assertEqual(
                    [f for f in os.listdir(os.path.join(ws_dir, "System")) if f.endswith(".db")],
                    [],
                )
            finally:
                backing.close()

            # Simulate an INVALID offline edit directly on disk while unmounted
            with open(os.path.join(ws_dir, "Desktop", "Constants", "four.i32"), "wb") as fh:
                fh.write(b"999999999999999\n")

            # Re-open store -> must preserve stable object_id AND surface Conflict record!
            backing2 = BackingDir(ws_dir)
            try:
                store2 = WorkspaceStore("home", backing2)
                reloaded = store2.get_by_path("/Desktop/Constants/four.i32")
                self.assertIsNotNone(reloaded)
                self.assertEqual(reloaded["object_id"], oid)
                self.assertEqual(reloaded["type_name"], "i32")
                self.assertIsNotNone(reloaded["conflict_id"])
                conflicts = store2.list_conflicts()
                self.assertEqual(len(conflicts), 1)
                cfile = os.path.join(ws_dir, "System", "Conflicts", f"{reloaded['conflict_id']}.record")
                self.assertTrue(os.path.isfile(cfile))
                with open(cfile, encoding="utf-8") as fh:
                    rec = json.load(fh)
                self.assertEqual(rec["virtual_path"], "/Desktop/Constants/four.i32")
            finally:
                backing2.close()

    def test_list_workspaces_discovers_uninitialized_top_level_dirs_and_ignores_dotfiles(self):
        from gi.repository import Gio, GLib
        from civil_workspaces.manager import WorkspaceManager

        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "Workspaces")
            os.makedirs(root)
            mgr = WorkspaceManager(workspaces_root=root)
            self.assertEqual(mgr.list_workspaces(), [])

            # Watch root with Gio.FileMonitor (same mechanism as InspectorWindow)
            events: list[str] = []
            loop = GLib.MainLoop()
            monitor = Gio.File.new_for_path(root).monitor_directory(
                Gio.FileMonitorFlags.WATCH_MOVES, None
            )

            def on_changed(_m, f, _of, ev):
                if ev == Gio.FileMonitorEvent.CREATED:
                    events.append(f.get_basename())
                    loop.quit()

            monitor.connect("changed", on_changed)
            GLib.timeout_add(2000, loop.quit)
            GLib.idle_add(lambda: (os.mkdir(os.path.join(root, "ford-escape-maintenance")), False)[1])
            loop.run()
            monitor.cancel()

            self.assertIn("ford-escape-maintenance", events)
            os.mkdir(os.path.join(root, ".Trash-1000"))

            listed = mgr.list_workspaces()
            self.assertEqual([w["name"] for w in listed], ["ford-escape-maintenance"])
            self.assertFalse(listed[0]["initialized"])
            self.assertTrue(listed[0]["is_empty"])


if __name__ == "__main__":
    unittest.main()
