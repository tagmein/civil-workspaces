# Civil Workspaces — Multi-Workspace Linux Framework Specification

## Goal

Civil Workspaces is a Fedora-friendly, user-space Linux framework that presents named, editable workspace trees under `~/Workspaces/<name>` (for example `~/Workspaces/home`, `~/Workspaces/office`, `~/Workspaces/ford-escape-maintenance`) over data stored either directly inside each workspace as literal Civil-format files or projected live from external host folders via adapters.

Each named workspace functions as a self-contained user-facing ontology connecting objects by stable identity, authoritative type, and relationships—with **zero SQL, zero SQLite, and zero hidden external databases**. Every piece of workspace state and metadata lives strictly inside `~/Workspaces/<name>/System/` in Civil's own literal file formats (`.dict`, `.record`, `.list`, `.u64`, `.i32`, `.str`, etc.).

## Architecture

```text
Fedora Top Bar (GNOME Shell 51 Extension: civil-workspaces@tagmein)
GTK4/Libadwaita Inspector (civil-workspace-inspector)   Civil Launcher (civil-launcher)   cws CLI
                         \                                  |                               /
                          \─────────────── D-Bus (in.tagme.civil.workspaces1) ─────────────/
                                                            │
GNOME Files (+ Nautilus ext) / shell / apps                 ▼
             │ normal POSIX operations               civil-workspacesd (systemd --user)
             ▼                                       ├── ~/Workspaces/ ($CIVIL_WORKSPACES_ROOT) inotify watcher
   ~/Workspaces/<name> — independent pure-Python     ├── cross-workspace authority guard & ws:// resolver
             │           FUSE3 overmount (/dev/fuse) └── per-workspace VFS sessions & ExternalMountWatcher
             ▼
   backing_root_fd (*at syscalls beneath mount)
   ├── User files & Civil app folders (Desktop/Constants/four.i32, bin/hello.sh, Todos.cwapp, ...)
   └── System/ (hidden from root readdir by default; always directly accessible at /System)
       ├── workspace.record      (workspace_id, name, auto_mount, show_system, created_at)
       ├── objects.dict          (object_id -> object metadata)
       ├── paths.dict            (virtual_path -> object_id)
       ├── inodes.dict           (object_id -> uint64 inode)
       ├── next_ino.u64          (next monotonic inode counter)
       ├── relationships.list    (object relationships & .ref / .cwapp edges)
       ├── history.list          (recent mutation events)
       ├── launcher_recents.list (recent Civil Launcher apps inside this workspace)
       ├── Mounts/*.{mount,record,dict} & *.preview.record
       └── Conflicts/*.record    (surfaced competing or invalid edits)
```

## Multi-Workspace Lifecycle

- **Discovery**: `~/Workspaces/` (overridable via `CIVIL_WORKSPACES_ROOT` or `--root`) is a standard directory. Any subdirectory containing `System/workspace.record` is discovered automatically.
- **Creation**:
  - CLI: `cws create <name>` (or `cws init <name>` for adopting a non-empty existing folder).
  - Filesystem: `mkdir ~/Workspaces/<name>` (or "New Folder" in GNOME Files) automatically initializes and mounts an empty non-dotfile directory; dotfiles (`.Trash*`, `.*`) and temporary suffixes (`~`, `.tmp`, `.swp`, `.part`) are ignored. Non-empty non-Civil folders are never silently mutated or shadowed.
  - Top Bar & Inspector: Click **New Workspace…** in the Civil top bar dropdown or the Inspector menu/header.
- **Mount / Unmount**: Individual workspaces mount and unmount independently (`cws mount <name>`, `cws unmount <name>`, Inspector dashboard toggle, or top bar toggle). Clean service shutdown unmounts all active workspaces via `fusermount3 -u` (with `-uz` fallback).
- **System Visibility**: `/System` is hidden from root `readdir` listings by default (`show_system: false` in `System/workspace.record`) while remaining directly accessible at `~/Workspaces/<name>/System`. Toggle per workspace with `cws show-system <name> [--off]`, or globally via `civil-workspacesd --show-system` / `CIVIL_SHOW_SYSTEM=1`.
- **Deletion**: Requires explicit CLI confirmation (`cws delete <name>`), moving the unmounted workspace to standard desktop Trash via `gio trash` by default (`--purge` for permanent deletion).

## Core Model & Mount Registry

Each object has a stable UUIDv4 `object_id`, authoritative `type_name`, POSIX metadata (`mode`, `uid`, `gid`, timestamps), optional source binding & provenance, optional `.cws.dict` sidecar link, and relationships. Moving a virtual path updates only the path mapping and never invalidates references (`<uuid>` or cross-workspace `ws://<workspace>/<uuid>`).

Mount definitions live inside `~/Workspaces/<name>/System/Mounts/` as `.record`/`.dict` JSON files (or `key: value` `.mount` text files) specifying:
- `virtual`: workspace-relative mount target (e.g. `/foo/bar`)
- `source`: backing source path (e.g. `~/Documents/project123/example/dir/path/bar`)
- `adapter`: `filesystem` (implemented via `FilesystemAdapter` + recursive `pyinotify` external change watcher; `workspace` is accepted by the spec parser and reserved for future cross-workspace mounts)
- `permissions`: `rw` or `ro`
- `on_rename`: `propagate`, `detach`, or `forbid`
- `on_delete`: `propagate`, `untrack`, or `forbid`
- `write_authority`: `workspace` (default), `source`, or `shared`
- `conflict_policy`: `fail_on_conflict` (default), `keep_both`, `source_wins`, or `workspace_wins`

Single write authority is the default; `shared` requires an explicit conflict policy. Validation blocks recursive self-mounts, blocks shadowing existing Workspace-owned files, and blocks another named workspace from silently claiming overlapping `rw` write authority over the same external host path. Staged mount specs (`*.mount.staged`, `*.record.staged`, `*.dict.staged`) produce a sibling `*.preview.record` report before applying, and `cws mount-map preview <workspace> <spec_file>` validates specs for unmounted workspaces.

## Typed Files, Streaming OS Files & Sidecars

Authoritative Workspace types are inferred on creation from suffixes and stored in `System/objects.dict`:
- **Scalars (23)**: `.bool` (normalized to 1-byte `0`/`1`, accepting `0`/`1`, `true`/`false`, `yes`/`no`, `on`/`off`, `t`/`f`, `y`/`n`), `.i8`, `.i16`, `.i32`, `.i64`, `.i128`, `.u8`, `.u16`, `.u32`, `.u64`, `.u128`, `.f32`, `.f64`, `.dec`, `.str`, `.bytes`, `.date`, `.time`, `.datetime`, `.duration`, `.uuid`, `.uri`, `.path`.
- **Composites & References (6)**: `.list`, `.dict`, `.set`, `.record`, `.ref`, `.cwapp` (including parameterized suffixes such as `samples.i32.list` for `list<i32>`, `tags.str.set`, and `scores.f64.dict`).
- **Ordinary OS `file` Type & Streaming I/O**: Files without a Civil typed suffix are tracked as authoritative type `file` with GLib/Gio content-sniffed `mime_type`. Both `file` and `.bytes` objects stream directly via `pread`/`pwrite` on open backing/adapter file descriptors rather than buffering entire payloads in RAM.
- **Custom Metadata Sidecars (`.cws.dict`)**: Creating `<filename>.cws.dict` attaches validated dictionary metadata to `<filename>`, linked via `sidecar_path`/`sidecar_for` and `user.civil.sidecar`, and automatically co-moves/co-renames alongside its target file.

Renaming a file does not silently reinterpret its type; conflicting typed-suffix renames are rejected with `EINVAL`, and explicit type conversion is performed via `cws convert` or the GTK4 Inspector.

## Civil Launcher & One-Click `.cwapp` Applications

Civil Launcher (`civil-launcher` / `in.tagme.civil.launcher.desktop`) is a zero-script, pure-data GTK4/Libadwaita/Cairo runtime (`cws launch` for Home, `cws launch <folder|app.cwapp>` to run an app):
- **Declarative UI & Rules**: Renders `View.chain`, `UI.chain`, `view.chain.dict`, or `view.dict` trees built from `.chain` / `.block` folders and reusable `Components/` templates, paired with declarative `rules.dict` / `Rules/*.dict` (`defaults`, `session_defaults`, `key_bindings`, `actions`, `projections`, and `$grid_scene` Cairo draw-command generation). Plain folders containing typed Civil files without a `View.chain` automatically get a synthesized reactive editor UI.
- **Sessions, Window Config & Recents**: `session.mode.str` selects `shared` state (default) or `isolated` per-window sessions under `Sessions/sessionN/` coordinate-locked with shared `flock` locks in `/tmp/civil-launcher-locks/`. Launching an `isolated` sessioned folder or `.cwapp` (in any mode: folder, unpacked stub, or packed ZIP) always prompts you to pick an existing session or start a new one (unless `--session` or `--new-session` is specified on the CLI), and the same session can be open across multiple windows simultaneously with live file-backed sync across all instances. Window metadata layers `Sessions/<id>/` > `<app>.cws.dict` sidecar > app scalars > defaults. `F11` toggles fullscreen with an auto-hiding top bar. Launched workspace apps are recorded in `<workspace>/System/launcher_recents.list` and appear in Civil Launcher Home only while their workspace is mounted.
- **One-Click `.cwapp` GNOME Files Integration**: `.cwapp` files (`application/x-civil-app`) bind to `in.tagme.civil.launcher.desktop`, launching on single-click or double-click per GNOME Files preferences in two dotfile-free modes:
  - **Unpacked Side-by-Side Mode (`<Name>.cwapp` + `<Name>/`)**: `<Name>.cwapp` is a 3-byte `{}\n` JSON stub (or `{"folder": "..."}` / `"ws://<workspace>/<uuid>"` pointer) sitting beside visible `<Name>/` with zero `.<Name>` hidden dotfiles. Clicking `<Name>.cwapp` in GNOME Files runs `<Name>/` directly in-place. Created via `cws pack --unpacked <folder>` or right-click **"Create Unpacked .cwapp Launcher"**.
  - **Packed Self-Contained Bundle Mode (`<Name>.cwapp` binary-native ZIP)**: `<Name>.cwapp` is a self-contained ZIP archive holding the entire Civil app folder tree. Clicking a packed `<Name>.cwapp` auto-unpacks it to an isolated temporary runtime directory, runs it in `Civil Launcher`, syncs state mutations atomically back into `<Name>.cwapp`, and removes the temporary directory on exit. Right-clicking an unpacked `.cwapp` or runnable folder and choosing **"Pack into .cwapp…"** opens the Libadwaita **Confirm Pack** dialog (`civil-launcher --confirm-pack <path>`) with an optional unchecked-by-default **"Delete external folder after packing"** checkbox (`cws pack [--delete-folder] <folder|app.cwapp>`). Right-clicking a packed `.cwapp` and choosing **"Unpack .cwapp"** (`civil-launcher --confirm-unpack <app.cwapp>` or `cws unpack [--overwrite] <app.cwapp>`) extracts `<Name>/` beside `<Name>.cwapp` and resets `<Name>.cwapp` back to the 3-byte `{}\n` unpacked stub.
- **Shipped Examples**: `examples/Mouse` (`examples/Mouse.cwapp`) and `examples/Todos` (`examples/Todos.cwapp`) demonstrate pure-data Civil apps with zero application scripts.

## Filesystem Behavior, CLI & Desktop Integration

- **FUSE3 Mount Options**: Mounted via a pure-Python `/dev/fuse` + `fusermount3` low-level wire engine with `rw,nosuid,nodev,default_permissions,fsname=civil-workspace:<name>,subtype=civilfs` (never `noexec`): `chmod +x` on a valid `#!` script enables direct execution, while non-executable typed scalars like `4` return `ENOEXEC`.
- **Atomic-Save Workflows**: Editor atomic saves (`write .tmp` -> `rename` over existing target) validate against the target's authoritative type and preserve its `object_id`, `ino`, and relationships.
- **Extended Attributes (8)**: `user.civil.workspace`, `user.civil.object_id`, `user.civil.type`, `user.civil.authority`, `user.civil.mime_type`, `user.civil.sidecar`, `user.civil.source_path`, and `user.civil.conflict`.
- **CLI Commands (`cws`)**: `list`/`status`, `create`, `init`, `mount`, `unmount`, `delete`, `open`, `launch [folder|app.cwapp]`, `pack [--delete-folder|--unpacked]`, `unpack [--overwrite]`, `show-system`, `inspect [path] [--print|--json]`, `convert`, `mount-map preview`, `conflicts`, `resolve`, `about`, `install-desktop`, and `uninstall-desktop`.
- **Fedora Desktop Integration**: `cws install-desktop` installs user-space binaries into `~/.local/bin/`, XDG MIME types (`application/x-civil-app` and all Civil types), Hicolor icons, `.desktop` launchers (`in.tagme.civil.inspector.desktop`, `in.tagme.civil.launcher.desktop`), the `civil-workspaces.service` `systemd --user` unit, organized New Document templates in `~/Templates/Civil/`, the Nautilus Python extension (`civil_workspaces_nautilus.py` for **New Civil Value**, **Inspect in Civil Workspaces**, **Open in Civil Launcher**, **Pack into .cwapp…**, **Create Unpacked .cwapp Launcher**, **Unpack .cwapp**, and **Open App Folder in Files** / **Open External Folder in Files**), and the `civil-workspaces@tagmein` GNOME Shell 51 Top Bar extension (`Open ~/Workspaces in Files`, `New Workspace…`, `Civil Launcher…`, `Workspace Inspector…`, and `About Civil Workspaces…`). Both Civil Launcher, Workspace Inspector, and the Top Bar menu expose a bottom **About Civil Workspaces…** item opening a detailed Libadwaita About modal with credits, release notes, links, and live diagnostics.
