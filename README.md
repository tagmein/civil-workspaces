# Civil Workspaces

A Fedora-friendly, user-space Linux framework presenting named, editable workspace trees under `~/Workspaces/<name>` powered by a pure-Python FUSE3 filesystem, validated typed Civil files (`.i32`, `.bool`, `.str`, `.dict`, `.list`, `.record`, `.ref`, `.cwapp`, etc.), streamed OS files with `.cws.dict` sidecars, live bidirectional host-folder mounts, a pure-data GTK4/Libadwaita `Civil Launcher`, a `Civil Workspace Inspector`, GNOME Files right-click integration, and a GNOME Shell Top Bar indicator.

---

## Prerequisites (Fedora 45+)

Install the required system packages (GTK 4, Libadwaita, PyGObject, pycairo, pyinotify, FUSE3, GNOME Files extension support, and XDG MIME/desktop tools):

```bash
sudo dnf install -y \
  python3 python3-gobject python3-cairo python3-pyinotify \
  gtk4 libadwaita fuse3 nautilus-python \
  shared-mime-info desktop-file-utils
```

*(Or let `./scripts/install --install-deps` run this `dnf install` step for you.)*

---

## Installation on Fedora 45+

Clone or open the repository directory and run:

```bash
./scripts/install
```

This checks dependencies and installs everything into user-space (`~/.local/` and `~/.config/systemd/user/`, no root required once RPM dependencies are present):

- Executables symlinked into `~/.local/bin/`: `cws`, `civil-workspacesd`, `civil-workspace-inspector`, `civil-launcher`
- User systemd unit (`~/.config/systemd/user/civil-workspaces.service`) + D-Bus session activation (`~/.local/share/dbus-1/services/in.tagme.civil.workspaces1.service`), enabled and started automatically
- Custom XDG MIME package (`application/x-civil-app` and all Civil file types), `.desktop` launchers, Hicolor icons, and `~/Templates/Civil/` New Document templates
- GNOME Files (Nautilus) Python extension (`~/.local/share/nautilus-python/extensions/civil_workspaces_nautilus.py`)
- GNOME Shell 51+ Top Bar extension (`~/.local/share/gnome-shell/extensions/civil-workspaces@tagmein/`)

### Post-Install Activation Notes

- **PATH**: Make sure `~/.local/bin` is in your `$PATH` (Fedora's default `~/.bashrc` includes it).
- **GNOME Files**: Run `nautilus -q` (or pass `./scripts/install --reload-nautilus`) so Files picks up right-click actions cleanly.
- **GNOME Shell Top Bar (Wayland)**: On a fresh first-time install under Wayland, sign out and back in once so GNOME Shell discovers `civil-workspaces@tagmein` if it wasn't loaded yet.

---

## Management Scripts (`./scripts/`)

| Script | Purpose |
| --- | --- |
| `./scripts/install` | Install desktop integration, enable systemd & extension, restart daemon (`--install-deps`, `--no-templates`, `--reload-nautilus`) |
| `./scripts/uninstall` | Remove desktop integration, disable service & extension, preserve `~/Workspaces` data (`--home DIR`) |
| `./scripts/restart` | Reload systemd unit and restart `civil-workspaces.service` (`--extension`, `--nautilus`) |
| `./scripts/start` | Start `civil-workspaces.service` and print workspace mount status |
| `./scripts/stop` | Stop `civil-workspaces.service` and cleanly unmount all active workspaces |
| `./scripts/status` | Show `civil-workspaces.service`, GNOME Shell extension state, and workspace mounts |
| `./scripts/logs` | Follow live `journalctl --user -u civil-workspaces.service` logs (`--no-follow` for snapshot) |
| `./scripts/test` | Run full test suite (`--headless` to run non-FUSE tests inside restricted environments) |

---

## Quick Start

### Workspaces & Bidirectional Host Mounts

```bash
cws create home              # Create & mount ~/Workspaces/home
cws init existing-folder     # Adopt an existing folder under ~/Workspaces/
cws status                   # List workspaces, mount status, and conflict counts
cws open home                # Open workspace in GNOME Files
```

To create a live two-way read/write host mount, add a `.mount`, `.record`, or `.dict` definition inside `~/Workspaces/<name>/System/Mounts/` (for example `System/Mounts/project.mount`):

```yaml
virtual: /Project
source: /home/you/code/project
adapter: filesystem
permissions: rw
```

### Civil Launcher, Inspector & `.cwapp` Apps

```bash
cws launch                   # Open Civil Launcher Home
cws launch examples/Mouse    # Launch a sessioned app (prompts to pick/resume or open live)
cws inspect path/to/file     # Open GTK4/Libadwaita Civil Workspace Inspector (--print for CLI)
```

Pure-data Civil applications can run in GNOME Files as one-click `.cwapp` launchers in two dotfile-free modes:
- **Unpacked Side-by-Side (`<Name>.cwapp` + `<Name>/`)**: Clicking `<Name>.cwapp` runs the sibling folder in-place (`cws pack --unpacked <folder>` or Nautilus **Create Unpacked .cwapp Launcher**).
- **Packed ZIP Bundle (`<Name>.cwapp`)**: Self-contained binary-native ZIP created via `cws pack <folder>` (add `--delete-folder` to remove the source folder) or Nautilus **Pack into .cwapp…**. Launching auto-unpacks to an isolated runtime directory, syncs state mutations back into `<Name>.cwapp`, and supports live multi-window sharing on the same session.

---

## Full Specification

See [SPEC.md](SPEC.md) for the complete architecture, type system bounds, mount conflict policies, extended attributes, and desktop integration reference.
