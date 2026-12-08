import errno
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest

from civil_workspaces.manager import WorkspaceManager


def _read_text(path: str) -> str:
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def _wait_until(predicate, timeout=5.0, step=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return False


class TestLiveFuseMultiWorkspace(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="civil-ws-test-")
        self.root = os.path.join(self._tmp.name, "Workspaces")
        self.external = os.path.join(
            self._tmp.name, "Documents", "project123", "example", "dir", "path", "bar"
        )
        os.makedirs(self.root)
        os.makedirs(self.external)
        self._procs: list[subprocess.Popen] = []
        self._mgrs: list[WorkspaceManager] = []

    def tearDown(self):
        for p in self._procs:
            if p.poll() is None:
                p.send_signal(signal.SIGTERM)
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
            for stream in (p.stdout, p.stderr):
                if stream is not None:
                    stream.close()
        for m in self._mgrs:
            try:
                m.stop_all()
            except Exception:
                pass
        self._tmp.cleanup()

    def _repo_root(self) -> str:
        return os.path.dirname(os.path.dirname(os.path.realpath(__file__)))

    def test_daemon_subprocess_full_mvp_and_sigterm_unmount(self):
        """Runs the real `civil-workspacesd` binary as an independent OS process."""
        daemon_bin = os.path.join(self._repo_root(), "bin", "civil-workspacesd")
        proc = subprocess.Popen(
            [sys.executable, daemon_bin, "--root", self.root, "--no-dbus"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self._procs.append(proc)
        time.sleep(0.3)
        self.assertIsNone(proc.poll(), "civil-workspacesd exited unexpectedly on startup")

        # 1. mkdir ~/Workspaces/<name> auto-initializes & mounts multiple named workspaces!
        home = os.path.join(self.root, "home")
        office = os.path.join(self.root, "office")
        car_ws = os.path.join(self.root, "ford-escape-maintenance")
        for d in (home, office, car_ws):
            os.mkdir(d)
        for d in (home, office, car_ws):
            self.assertTrue(
                _wait_until(lambda p=d: os.path.ismount(p), timeout=5.0),
                f"Workspace {d} did not auto-mount via mkdir",
            )

        # Dotfiles and non-empty non-Civil folders must NOT be auto-mounted or shadowed
        os.mkdir(os.path.join(self.root, ".Trash-1000"))
        staged_dir = os.path.join(self._tmp.name, "staged-nonempty")
        os.mkdir(staged_dir)
        with open(os.path.join(staged_dir, "keep.txt"), "w", encoding="utf-8") as fh:
            fh.write("do not shadow")
        nonempty_dst = os.path.join(self.root, "existing-stuff")
        os.rename(staged_dir, nonempty_dst)
        time.sleep(0.25)
        self.assertFalse(os.path.ismount(nonempty_dst))
        self.assertTrue(os.path.isfile(os.path.join(nonempty_dst, "keep.txt")))

        # 2. Create & read .i32 via shell tools; reject out-of-range writes preserving prior value
        os.makedirs(os.path.join(home, "Desktop", "Constants"), exist_ok=True)
        four_path = os.path.join(home, "Desktop", "Constants", "four.i32")
        res_ok = subprocess.run(
            f"echo 4 > '{four_path}'", shell=True, capture_output=True, text=True
        )
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
        self.assertEqual(_read_text(four_path).strip(), "4")

        res_bad = subprocess.run(
            f"echo 999999999999 > '{four_path}'", shell=True, capture_output=True, text=True
        )
        self.assertNotEqual(res_bad.returncode, 0, "Out-of-range .i32 write should fail")
        self.assertEqual(_read_text(four_path).strip(), "4")

        # Parameterized list: samples.i32.list
        samples_path = os.path.join(home, "Desktop", "Constants", "samples.i32.list")
        with open(samples_path, "w", encoding="utf-8") as fh:
            fh.write("[1, 2, 3]\n")
        self.assertEqual(json.loads(_read_text(samples_path)), [1, 2, 3])
        with self.assertRaises(OSError):
            with open(samples_path, "w", encoding="utf-8") as fh:
                fh.write("[1, 999999999999]\n")
        self.assertEqual(json.loads(_read_text(samples_path)), [1, 2, 3])

        # 3. Stable object_id across mv, rename-type guard, and editor atomic-save
        orig_oid = os.getxattr(four_path, "user.civil.object_id").decode()
        self.assertEqual(os.getxattr(four_path, "user.civil.type").decode(), "i32")
        os.makedirs(os.path.join(home, "Archive"), exist_ok=True)
        moved_four = os.path.join(home, "Archive", "four.i32")
        os.rename(four_path, moved_four)
        self.assertEqual(os.getxattr(moved_four, "user.civil.object_id").decode(), orig_oid)

        with self.assertRaises(OSError) as ctx_ren:
            os.rename(moved_four, os.path.join(home, "Archive", "four.f64"))
        self.assertEqual(ctx_ren.exception.errno, errno.EINVAL)

        tmp_save = os.path.join(home, "Archive", ".goutputstream-abc")
        with open(tmp_save, "w", encoding="utf-8") as fh:
            fh.write("42\n")
        os.replace(tmp_save, moved_four)
        self.assertEqual(_read_text(moved_four).strip(), "42")
        self.assertEqual(os.getxattr(moved_four, "user.civil.object_id").decode(), orig_oid)

        with open(tmp_save, "w", encoding="utf-8") as fh:
            fh.write("not-an-int\n")
        with self.assertRaises(OSError):
            os.replace(tmp_save, moved_four)
        self.assertEqual(_read_text(moved_four).strip(), "42")
        os.unlink(tmp_save)

        # 4. Script chmod +x & direct execution; verify integer `42` does NOT become a program
        os.makedirs(os.path.join(home, "bin"), exist_ok=True)
        script = os.path.join(home, "bin", "hello.sh")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write("#!/usr/bin/env bash\necho 'hello-from-civil-workspace'\n")
        os.chmod(script, 0o755)
        self.assertTrue(bool(os.stat(script).st_mode & stat.S_IXUSR))
        run_script = subprocess.run([script], capture_output=True, text=True, timeout=5)
        self.assertEqual(run_script.returncode, 0, run_script.stderr)
        self.assertEqual(run_script.stdout.strip(), "hello-from-civil-workspace")

        os.chmod(moved_four, 0o755)
        with self.assertRaises(OSError) as ctx_exec:
            subprocess.run([moved_four], capture_output=True, text=True, timeout=5)
        self.assertEqual(ctx_exec.exception.errno, errno.ENOEXEC)

        # 5. System/Mounts/ prefix mount + staged preview + real-file sync + authority guards
        mounts_dir = os.path.join(home, "System", "Mounts")
        mount_spec_text = f"virtual: /foo/bar\nsource: {self.external}\n"
        with open(os.path.join(mounts_dir, "bar.mount.staged"), "w", encoding="utf-8") as fh:
            fh.write(mount_spec_text)
        preview_file = os.path.join(mounts_dir, "bar.mount.preview.record")
        self.assertTrue(os.path.isfile(preview_file))
        self.assertTrue(json.loads(_read_text(preview_file))["valid"])

        with open(os.path.join(mounts_dir, "bar.mount"), "w", encoding="utf-8") as fh:
            fh.write(mount_spec_text)

        temp_virt = os.path.join(home, "foo", "bar", "current_temp.i32")
        temp_real = os.path.join(self.external, "current_temp.i32")
        with open(temp_virt, "w", encoding="utf-8") as fh:
            fh.write("72\n")
        self.assertTrue(os.path.isfile(temp_real))
        self.assertEqual(_read_text(temp_real).strip(), "72")

        # Cross-workspace write-authority guard blocks `office` from silently claiming same rw source
        with self.assertRaises(OSError):
            with open(os.path.join(office, "System", "Mounts", "bar.mount"), "w", encoding="utf-8") as fh:
                fh.write(mount_spec_text)

        # Shadowing guard blocks mounting over existing Workspace-owned `/Archive`
        other_ext = os.path.join(self._tmp.name, "other_ext")
        os.makedirs(other_ext)
        with self.assertRaises(OSError):
            with open(os.path.join(mounts_dir, "shadow.mount"), "w", encoding="utf-8") as fh:
                fh.write(f"virtual: /Archive\nsource: {other_ext}\n")

        # 6. External modification -> valid refresh & invalid edit conflict surfacing
        with open(temp_real, "w", encoding="utf-8") as fh:
            fh.write("68\n")
        self.assertTrue(
            _wait_until(lambda: _read_text(temp_virt).strip() == "68", timeout=3.0),
            "Valid external change did not refresh through FUSE",
        )

        with open(temp_real, "w", encoding="utf-8") as fh:
            fh.write("broken-temp\n")
        conflicts_dir = os.path.join(home, "System", "Conflicts")
        self.assertTrue(
            _wait_until(
                lambda: any(f.endswith(".record") for f in os.listdir(conflicts_dir)),
                timeout=3.0,
            ),
            "Invalid external edit did not surface conflict in System/Conflicts/",
        )
        cid = os.getxattr(temp_virt, "user.civil.conflict").decode()
        self.assertTrue(os.path.isfile(os.path.join(conflicts_dir, f"{cid}.record")))

        # 7. Clean SIGTERM shutdown unmounts ALL workspaces and leaves literal Civil files intact
        proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=5)
        self.assertEqual(rc, 0)
        for d in (home, office, car_ws):
            self.assertFalse(os.path.ismount(d), f"Stale mount remained at {d}")
        self.assertEqual(_read_text(os.path.join(home, "Archive", "four.i32")).strip(), "42")
        self.assertTrue(os.path.isfile(os.path.join(home, "System", "objects.dict")))
        self.assertTrue(os.path.isfile(os.path.join(home, "System", "workspace.record")))

    def test_manager_api_independent_unmount_cross_ref_convert_and_resolve(self):
        mgr = WorkspaceManager(workspaces_root=self.root)
        self._mgrs.append(mgr)
        mgr.start(auto_mount=True, watch_root=False)

        mgr.create_workspace("home")
        mgr.create_workspace("office")
        home = os.path.join(self.root, "home")
        office = os.path.join(self.root, "office")

        four_path = os.path.join(home, "four.i32")
        with open(four_path, "w", encoding="utf-8") as fh:
            fh.write("4\n")
        oid = os.getxattr(four_path, "user.civil.object_id").decode()

        # Cross-workspace .ref from office -> ws://home/<oid>
        ref_path = os.path.join(office, "link.ref")
        with open(ref_path, "w", encoding="utf-8") as fh:
            fh.write(f"ws://home/{oid}\n")

        # Move four.i32 -> Constants/four.i32 and verify cross-workspace .ref still resolves!
        os.makedirs(os.path.join(home, "Constants"))
        moved = os.path.join(home, "Constants", "four.i32")
        os.rename(four_path, moved)
        ref_info = mgr.inspect_path(ref_path)
        self.assertEqual(ref_info["relationships"][0]["resolved"]["virtual_path"], "/Constants/four.i32")

        # Explicit type conversion i32 -> f64
        conv = mgr.convert_path(moved, "f64", rename_suffix=True)
        self.assertEqual(conv["type_name"], "f64")
        self.assertEqual(conv["virtual_path"], "/Constants/four.f64")
        self.assertEqual(_read_text(os.path.join(home, "Constants", "four.f64")).strip(), "4.0")

        # Independent unmount of `office` keeps `home` mounted and leaves `office` literal files on disk
        mgr.unmount_workspace("office")
        self.assertFalse(os.path.ismount(office))
        self.assertTrue(os.path.ismount(home))
        self.assertTrue(os.path.isfile(os.path.join(office, "link.ref")))
        self.assertTrue(os.path.isfile(os.path.join(office, "System", "objects.dict")))

        mgr.stop_all()
        self.assertFalse(os.path.ismount(home))

    def test_file_type_streaming_large_io_sidecar_comove_and_no_truncation(self):
        mgr = WorkspaceManager(workspaces_root=self.root)
        self._mgrs.append(mgr)
        mgr.start(auto_mount=True, watch_root=False)

        mgr.create_workspace("home")
        home = os.path.join(self.root, "home")

        # 1. Streamed large OS 'file' (4 MiB binary) via pread/pwrite
        big_path = os.path.join(home, "archive.bin")
        payload = (b"CIVIL-STREAM-CHUNK-" * 64) * 3300  # ~4.0 MiB
        with open(big_path, "wb") as fh:
            fh.write(payload)
        with open(big_path, "rb") as fh:
            read_back = fh.read()
        self.assertEqual(len(read_back), len(payload))
        self.assertEqual(read_back[:128], payload[:128])
        self.assertEqual(read_back[-128:], payload[-128:])
        self.assertEqual(os.getxattr(big_path, "user.civil.type").decode(), "file")
        big_info = mgr.inspect_path(big_path)
        self.assertEqual(big_info["type_name"], "file")
        self.assertTrue(big_info["content_truncated"])

        # 2. Opt-in visible .cws.dict sidecar on foo.txt + automatic co-move/co-rename!
        txt_path = os.path.join(home, "foo.txt")
        with open(txt_path, "w", encoding="utf-8") as fh:
            fh.write("Hello large ordinary OS file!\n")
        self.assertEqual(os.getxattr(txt_path, "user.civil.type").decode(), "file")
        self.assertEqual(os.getxattr(txt_path, "user.civil.mime_type").decode(), "text/plain")

        sidecar_path = os.path.join(home, "foo.txt.cws.dict")
        with open(sidecar_path, "w", encoding="utf-8") as fh:
            fh.write('{"tags": ["notes", "important"], "author": "nate"}\n')
        self.assertEqual(os.getxattr(txt_path, "user.civil.sidecar").decode(), "/foo.txt.cws.dict")

        info_before = mgr.inspect_path(txt_path)
        self.assertEqual(info_before["sidecar_path"], "/foo.txt.cws.dict")
        self.assertEqual(json.loads(info_before["sidecar_content"])["author"], "nate")

        # Move/rename foo.txt -> Docs/bar.txt -> foo.txt.cws.dict MUST co-move to Docs/bar.txt.cws.dict!
        os.makedirs(os.path.join(home, "Docs"))
        moved_txt = os.path.join(home, "Docs", "bar.txt")
        moved_sc = os.path.join(home, "Docs", "bar.txt.cws.dict")
        os.rename(txt_path, moved_txt)
        self.assertFalse(os.path.exists(sidecar_path))
        self.assertTrue(os.path.isfile(moved_sc))
        self.assertEqual(os.getxattr(moved_txt, "user.civil.sidecar").decode(), "/Docs/bar.txt.cws.dict")
        self.assertEqual(json.loads(_read_text(moved_sc))["author"], "nate")

        # 3. Inspecting System/objects.dict (> 4 KiB) must NOT be chopped off!
        # Also verify System is hidden from root os.listdir(home) by default,
        # directly accessible at home/System, and toggleable via show_system flag.
        self.assertNotIn("System", os.listdir(home))
        self.assertTrue(os.path.isdir(os.path.join(home, "System")))
        self.assertIn("Mounts", os.listdir(os.path.join(home, "System")))

        mgr.set_show_system("home", True)
        self.assertIn("System", os.listdir(home))
        mgr.set_show_system("home", False)
        self.assertNotIn("System", os.listdir(home))

        objects_path = os.path.join(home, "System", "objects.dict")
        obj_info = mgr.inspect_path(objects_path)
        self.assertGreater(obj_info["size"], 4096)
        self.assertFalse(obj_info["content_truncated"])
        self.assertTrue(obj_info["is_readonly"])
        parsed_objects = json.loads(obj_info["content"])
        self.assertIsInstance(parsed_objects, dict)
        self.assertGreaterEqual(len(parsed_objects), 10)

        mgr.stop_all()


if __name__ == "__main__":
    unittest.main()
