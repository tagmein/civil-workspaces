import json
import os
import shutil
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET

from civil_workspaces.cli import install_desktop_integration, uninstall_desktop_integration


class TestDesktopBundle(unittest.TestCase):
    @property
    def repo_root(self) -> str:
        return os.path.dirname(os.path.dirname(os.path.realpath(__file__)))

    def test_mime_xml_well_formed(self):
        xml_path = os.path.join(self.repo_root, "assets", "mime", "civil-workspaces.xml")
        tree = ET.parse(xml_path)
        root = tree.getroot()
        mime_types = [
            el.attrib.get("type")
            for el in root
            if el.tag.endswith("mime-type")
        ]
        for expected in (
            "text/x-civil-i32",
            "text/x-civil-bool",
            "application/x-civil-list",
            "application/x-civil-dict",
            "application/x-civil-record",
            "application/x-civil-ref",
            "text/x-civil-mount",
            "application/x-civil-app",
        ):
            self.assertIn(expected, mime_types)

    def test_gnome_extension_metadata_and_packaging(self):
        ext_dir = os.path.join(
            self.repo_root, "assets", "gnome-extension", "civil-workspaces@tagmein"
        )
        with open(os.path.join(ext_dir, "metadata.json"), encoding="utf-8") as fh:
            meta = json.load(fh)
        self.assertEqual(meta["uuid"], "civil-workspaces@tagmein")
        self.assertIn("51", meta["shell-version"])
        self.assertTrue(os.path.isfile(os.path.join(ext_dir, "icons", "civil-favicon.png")))

        if shutil.which("gnome-extensions"):
            with tempfile.TemporaryDirectory() as out_dir:
                res = subprocess.run(
                    [
                        "gnome-extensions",
                        "pack",
                        "--force",
                        "--extra-source=icons",
                        f"--out-dir={out_dir}",
                        ext_dir,
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertTrue(
                    os.path.isfile(os.path.join(out_dir, "civil-workspaces@tagmein.shell-extension.zip"))
                )

    def test_install_and_uninstall_desktop_into_temp_home(self):
        with tempfile.TemporaryDirectory() as fake_home:
            # Pre-existing user template must be preserved across install & uninstall
            tmpl_dir = os.path.join(fake_home, "Templates")
            os.makedirs(tmpl_dir)
            keep_tmpl = os.path.join(tmpl_dir, "Empty Text File")
            with open(keep_tmpl, "w", encoding="utf-8") as fh:
                fh.write("")

            apps_dir = os.path.join(fake_home, ".local", "share", "applications")
            install_desktop_integration(home_dir=fake_home)
            self.assertTrue(os.path.islink(os.path.join(fake_home, ".local", "bin", "cws")))
            self.assertTrue(os.path.islink(os.path.join(fake_home, ".local", "bin", "civil-launcher")))
            self.assertTrue(
                os.path.isfile(os.path.join(apps_dir, "in.tagme.civil.inspector.desktop"))
            )
            self.assertTrue(
                os.path.isfile(os.path.join(apps_dir, "in.tagme.civil.launcher.desktop"))
            )
            self.assertTrue(
                os.path.isfile(
                    os.path.join(fake_home, ".config", "systemd", "user", "civil-workspaces.service")
                )
            )
            dbus_svc = os.path.join(
                fake_home, ".local", "share", "dbus-1", "services", "in.tagme.civil.workspaces1.service"
            )
            self.assertTrue(os.path.isfile(dbus_svc))
            with open(dbus_svc, encoding="utf-8") as fh:
                dbus_txt = fh.read()
            self.assertIn("SystemdService=civil-workspaces.service", dbus_txt)
            self.assertIn(os.path.join(fake_home, ".local", "bin", "civil-workspacesd"), dbus_txt)
            self.assertTrue(
                os.path.isfile(
                    os.path.join(fake_home, ".local", "share", "mime", "packages", "civil-workspaces.xml")
                )
            )
            self.assertTrue(
                os.path.isfile(
                    os.path.join(
                        fake_home,
                        ".local",
                        "share",
                        "gnome-shell",
                        "extensions",
                        "civil-workspaces@tagmein",
                        "extension.js",
                    )
                )
            )
            self.assertTrue(
                os.path.isfile(
                    os.path.join(
                        fake_home,
                        ".local",
                        "share",
                        "nautilus-python",
                        "extensions",
                        "civil_workspaces_nautilus.py",
                    )
                )
            )
            self.assertTrue(
                os.path.isfile(os.path.join(tmpl_dir, "Civil", "Integers", "Signed 32-bit.i32"))
            )
            self.assertTrue(
                os.path.isfile(os.path.join(tmpl_dir, "Civil", "Composites", "Dictionary.dict"))
            )
            self.assertTrue(os.path.isfile(keep_tmpl))
            self.assertTrue(
                os.path.isfile(
                    os.path.join(
                        fake_home,
                        ".local",
                        "share",
                        "icons",
                        "hicolor",
                        "128x128",
                        "apps",
                        "civil-workspaces.png",
                    )
                )
            )
            un = uninstall_desktop_integration(home_dir=fake_home)
            self.assertGreaterEqual(len(un["removed"]), 9)
            self.assertFalse(os.path.exists(dbus_svc))
            self.assertFalse(os.path.exists(os.path.join(tmpl_dir, "Civil")))
            self.assertTrue(os.path.isfile(keep_tmpl))

    def test_all_civil_templates_cover_all_types_and_nautilus_ext_compiles(self):
        import py_compile
        from civil_workspaces.templates import CIVIL_TEMPLATES
        from civil_workspaces.types import ALL_BASE_TYPES, validate_and_normalize

        covered: set[str] = set()
        for tmpl in CIVIL_TEMPLATES:
            if tmpl.type_name:
                validate_and_normalize(tmpl.type_name, tmpl.content)
                base = tmpl.type_name.split("<", 1)[0]
                covered.add(base)
        expected = ALL_BASE_TYPES - {"file"}
        self.assertEqual(expected - covered, set(), f"Missing template types: {expected - covered}")

        ext_py = os.path.join(
            self.repo_root, "assets", "nautilus-extension", "civil_workspaces_nautilus.py"
        )
        py_compile.compile(ext_py, doraise=True)
        with open(ext_py, encoding="utf-8") as fh:
            ext_src = fh.read()
        self.assertNotIn("from civil_workspaces", ext_src)
        self.assertNotIn("import civil_workspaces", ext_src)
        self.assertNotIn('f".{stem}"', ext_src)
        self.assertIn("Pack into .cwapp…", ext_src)
        self.assertIn("Unpack .cwapp", ext_src)
        self.assertIn("--confirm-pack", ext_src)
        self.assertIn("--confirm-unpack", ext_src)
        self.assertIn("Open App Folder in Files", ext_src)

    def test_about_metadata_and_desktop_cwapp_binding(self):
        from civil_workspaces.about import build_about_metadata

        launcher_desktop = os.path.join(
            self.repo_root, "assets", "applications", "in.tagme.civil.launcher.desktop"
        )
        with open(launcher_desktop, encoding="utf-8") as fh:
            desktop_txt = fh.read()
        self.assertIn("application/x-civil-app;", desktop_txt)

        ext_js = os.path.join(
            self.repo_root, "assets", "gnome-extension", "civil-workspaces@tagmein", "extension.js"
        )
        with open(ext_js, encoding="utf-8") as fh:
            ext_js_txt = fh.read()
        self.assertIn("About Civil Workspaces…", ext_js_txt)
        self.assertIn("--about", ext_js_txt)

        for mod_name in ("launcher.py", "inspector.py"):
            with open(
                os.path.join(self.repo_root, "src", "civil_workspaces", mod_name),
                encoding="utf-8",
            ) as fh:
                self.assertIn("About Civil Workspaces…", fh.read())

        with tempfile.TemporaryDirectory() as tmp:
            meta = build_about_metadata(workspaces_root=tmp)
        self.assertEqual(meta["application_name"], "Civil Workspaces")
        self.assertTrue(meta["version"])
        self.assertGreaterEqual(len(meta["credit_sections"]), 4)
        credits_text = "\n".join(
            entry for _, entries in meta["credit_sections"] for entry in entries
        )
        self.assertNotIn("Zero-SQL", credits_text)
        for token in (
            "GTK 4",
            "Libadwaita",
            "Cairo",
            "PyGObject",
            "pyinotify",
            "libfuse",
            "GNOME Files",
            "systemd",
            "D-Bus",
        ):
            self.assertIn(token, credits_text)
        self.assertIn("Workspaces Root", meta["debug_info"])
        root = ET.fromstring(f"<release>{meta['release_notes']}</release>")
        self.assertIsNotNone(root.find("ul"))

    def test_helper_scripts_and_readme_present(self):
        readme_path = os.path.join(self.repo_root, "README.md")
        self.assertTrue(os.path.isfile(readme_path))
        with open(readme_path, encoding="utf-8") as fh:
            readme_txt = fh.read()
        self.assertIn("Fedora 45", readme_txt)
        self.assertIn("./scripts/install", readme_txt)

        for name in ("install", "uninstall", "restart", "logs", "status", "start", "stop", "test"):
            script_path = os.path.join(self.repo_root, "scripts", name)
            self.assertTrue(os.path.isfile(script_path), f"Missing script: {script_path}")
            self.assertTrue(os.access(script_path, os.X_OK), f"Script not executable: {script_path}")

            syntax = subprocess.run(
                ["bash", "-n", script_path],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.assertEqual(syntax.returncode, 0, syntax.stderr)

            help_res = subprocess.run(
                [script_path, "--help"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.assertEqual(help_res.returncode, 0, help_res.stderr)
            self.assertIn("Usage:", help_res.stdout)


if __name__ == "__main__":
    unittest.main()
