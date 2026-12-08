// Civil Workspaces GNOME Shell 51 Top Bar Extension
// Displays the Civil favicon in the Fedora main OS top bar with a live workspace dropdown
// and one-click launch in GNOME Files (Nautilus).

import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';
import St from 'gi://St';

import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';

const DBUS_NAME = 'in.tagme.civil.workspaces1';
const DBUS_PATH = '/in/tagme/civil/workspaces1';
const DBUS_IFACE = 'in.tagme.civil.workspaces1';

const DBUS_XML = `
<node>
  <interface name="${DBUS_IFACE}">
    <method name="ListWorkspaces">
      <arg type="s" name="workspaces_json" direction="out"/>
    </method>
    <method name="MountWorkspace">
      <arg type="s" name="name" direction="in"/>
      <arg type="s" name="result_json" direction="out"/>
    </method>
    <method name="UnmountWorkspace">
      <arg type="s" name="name" direction="in"/>
      <arg type="s" name="result_json" direction="out"/>
    </method>
    <signal name="WorkspacesChanged"/>
  </interface>
</node>
`;

const CivilProxy = Gio.DBusProxy.makeProxyWrapper(DBUS_XML);

function launchInFiles(dirPath) {
    try {
        const uri = Gio.File.new_for_path(dirPath).get_uri();
        const ctx = global.create_app_launch_context(0, -1);
        Gio.AppInfo.launch_default_for_uri(uri, ctx);
    } catch (err) {
        logError(err, `Civil Workspaces: failed to open ${dirPath} in Files`);
    }
}

function spawnCivilCommand(exe, args = []) {
    try {
        const localBin = GLib.build_filenamev([GLib.get_home_dir(), '.local', 'bin', exe]);
        const bin = Gio.File.new_for_path(localBin).query_exists(null) ? localBin : exe;
        Gio.Subprocess.new([bin, ...args], Gio.SubprocessFlags.NONE);
    } catch (err) {
        logError(err, `Civil Workspaces: failed to run ${exe}`);
    }
}

function scanWorkspacesFallback(rootDir) {
    const out = [];
    try {
        const dir = Gio.File.new_for_path(rootDir);
        if (!dir.query_exists(null))
            return out;
        const enumerator = dir.enumerate_children(
            'standard::name,standard::type',
            Gio.FileQueryInfoFlags.NONE,
            null
        );
        let info;
        while ((info = enumerator.next_file(null)) !== null) {
            const name = info.get_name();
            if (!name || name.startsWith('.') || info.get_file_type() !== Gio.FileType.DIRECTORY)
                continue;
            const wsPath = GLib.build_filenamev([rootDir, name]);
            const recFile = Gio.File.new_for_path(
                GLib.build_filenamev([wsPath, 'System', 'workspace.record'])
            );
            out.push({
                name,
                path: wsPath,
                initialized: recFile.query_exists(null),
                mounted: false,
                conflict_count: 0,
            });
        }
        enumerator.close(null);
    } catch (err) {
        logError(err, 'Civil Workspaces: fallback directory scan failed');
    }
    out.sort((a, b) => a.name.localeCompare(b.name));
    return out;
}

const CivilIndicator = GObject.registerClass(
class CivilIndicator extends PanelMenu.Button {
    _init(extensionPath) {
        super._init(0.0, 'Civil Workspaces');
        this._extensionPath = extensionPath;
        this._workspacesRoot = GLib.build_filenamev([GLib.get_home_dir(), 'Workspaces']);
        this._proxy = null;
        this._signalId = 0;
        this._ownerSignalId = 0;
        this._rootMonitor = null;
        this._monitorSignalId = 0;

        const iconPath = GLib.build_filenamev([extensionPath, 'icons', 'civil-favicon.png']);
        const gicon = new Gio.FileIcon({file: Gio.File.new_for_path(iconPath)});
        this._panelIcon = new St.Icon({
            gicon,
            style_class: 'system-status-icon civil-panel-icon',
            icon_size: 18,
        });
        this.add_child(this._panelIcon);

        this._wsSection = new PopupMenu.PopupMenuSection();
        this.menu.addMenuItem(this._wsSection);

        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        const openRootItem = new PopupMenu.PopupImageMenuItem(
            'Open ~/Workspaces in Files',
            'folder-open-symbolic'
        );
        openRootItem.connect('activate', () => launchInFiles(this._workspacesRoot));
        this.menu.addMenuItem(openRootItem);

        const newWsItem = new PopupMenu.PopupImageMenuItem(
            'New Workspace…',
            'folder-new-symbolic'
        );
        newWsItem.connect('activate', () => {
            spawnCivilCommand('civil-workspace-inspector', ['--new-workspace']);
        });
        this.menu.addMenuItem(newWsItem);

        const launcherItem = new PopupMenu.PopupImageMenuItem(
            'Civil Launcher…',
            'applications-system-symbolic'
        );
        launcherItem.connect('activate', () => {
            spawnCivilCommand('civil-launcher');
        });
        this.menu.addMenuItem(launcherItem);

        const inspectorItem = new PopupMenu.PopupImageMenuItem(
            'Workspace Inspector…',
            'document-properties-symbolic'
        );
        inspectorItem.connect('activate', () => {
            spawnCivilCommand('civil-workspace-inspector');
        });
        this.menu.addMenuItem(inspectorItem);

        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        const aboutItem = new PopupMenu.PopupImageMenuItem(
            'About Civil Workspaces…',
            'help-about-symbolic'
        );
        aboutItem.connect('activate', () => {
            spawnCivilCommand('civil-workspace-inspector', ['--about']);
        });
        this.menu.addMenuItem(aboutItem);

        this.menu.connect('open-state-changed', (_menu, isOpen) => {
            if (isOpen)
                this._refresh();
        });

        this._initProxy();
        this._initRootMonitor();
        this._refresh();
    }

    _initRootMonitor() {
        try {
            const rootFile = Gio.File.new_for_path(this._workspacesRoot);
            if (!rootFile.query_exists(null))
                return;
            this._rootMonitor = rootFile.monitor_directory(Gio.FileMonitorFlags.WATCH_MOVES, null);
            this._monitorSignalId = this._rootMonitor.connect('changed', () => {
                this._refresh();
            });
        } catch (err) {
            logError(err, 'Civil Workspaces: root directory monitor failed');
        }
    }

    _initProxy() {
        try {
            this._proxy = new CivilProxy(
                Gio.DBus.session,
                DBUS_NAME,
                DBUS_PATH,
                (_proxy, err) => {
                    if (err)
                        return;
                    this._ownerSignalId = this._proxy.connect('notify::g-name-owner', () => {
                        this._refresh();
                    });
                    this._signalId = this._proxy.connectSignal('WorkspacesChanged', () => {
                        this._refresh();
                    });
                    this._refresh();
                }
            );
        } catch (err) {
            logError(err, 'Civil Workspaces: D-Bus proxy init failed');
        }
    }

    _refresh() {
        if (this._proxy && this._proxy.g_name_owner) {
            this._proxy.ListWorkspacesRemote((result, err) => {
                if (err || !result) {
                    this._renderWorkspaces(scanWorkspacesFallback(this._workspacesRoot), false);
                    return;
                }
                try {
                    const list = JSON.parse(result[0]);
                    this._renderWorkspaces(list, true);
                } catch (_e) {
                    this._renderWorkspaces(scanWorkspacesFallback(this._workspacesRoot), false);
                }
            });
        } else {
            this._renderWorkspaces(scanWorkspacesFallback(this._workspacesRoot), false);
        }
    }

    _renderWorkspaces(workspaces, daemonOnline) {
        this._wsSection.removeAll();

        const headerTitle = daemonOnline
            ? 'Civil Workspaces'
            : 'Civil Workspaces (service offline)';
        const header = new PopupMenu.PopupMenuItem(headerTitle, {reactive: false});
        header.label.style = 'font-weight: bold;';
        this._wsSection.addMenuItem(header);

        if (!workspaces || workspaces.length === 0) {
            const empty = new PopupMenu.PopupMenuItem('No workspaces yet', {reactive: false});
            this._wsSection.addMenuItem(empty);
            return;
        }

        for (const ws of workspaces) {
            const item = new PopupMenu.PopupBaseMenuItem({style_class: 'civil-ws-row'});

            const dot = new St.Label({
                text: ws.mounted ? '●' : '○',
                style_class: ws.mounted ? 'civil-ws-badge-mounted' : 'civil-ws-badge-unmounted',
                y_align: Clutter.ActorAlign.CENTER,
            });
            item.add_child(dot);

            const label = new St.Label({
                text: ws.name,
                x_expand: true,
                y_align: Clutter.ActorAlign.CENTER,
            });
            item.add_child(label);

            if (ws.conflict_count > 0) {
                const badge = new St.Label({
                    text: `⚠ ${ws.conflict_count}`,
                    style_class: 'civil-ws-conflict',
                    y_align: Clutter.ActorAlign.CENTER,
                });
                item.add_child(badge);
            }

            if (daemonOnline) {
                const toggleBtn = new St.Button({
                    style_class: 'civil-ws-action-btn',
                    child: new St.Icon({
                        icon_name: ws.mounted ? 'media-eject-symbolic' : 'media-playback-start-symbolic',
                        icon_size: 14,
                    }),
                });
                toggleBtn.connect('clicked', () => {
                    if (ws.mounted) {
                        this._proxy.UnmountWorkspaceRemote(ws.name, () => this._refresh());
                    } else {
                        this._proxy.MountWorkspaceRemote(ws.name, () => this._refresh());
                    }
                    return true;
                });
                item.add_child(toggleBtn);
            }

            // Primary click: ensure mounted if daemon online, then open directly in Files
            item.connect('activate', () => {
                if (daemonOnline && !ws.mounted && this._proxy) {
                    this._proxy.MountWorkspaceRemote(ws.name, () => {
                        launchInFiles(ws.path);
                        this._refresh();
                    });
                } else {
                    launchInFiles(ws.path);
                }
            });

            this._wsSection.addMenuItem(item);
        }
    }

    destroy() {
        if (this._rootMonitor) {
            if (this._monitorSignalId) {
                this._rootMonitor.disconnect(this._monitorSignalId);
                this._monitorSignalId = 0;
            }
            this._rootMonitor.cancel();
            this._rootMonitor = null;
        }
        if (this._proxy && this._ownerSignalId) {
            try {
                this._proxy.disconnect(this._ownerSignalId);
            } catch (_e) {
                // ignore
            }
            this._ownerSignalId = 0;
        }
        if (this._proxy && this._signalId) {
            try {
                this._proxy.disconnectSignal(this._signalId);
            } catch (_e) {
                // ignore
            }
            this._signalId = 0;
        }
        this._proxy = null;
        super.destroy();
    }
});

export default class CivilWorkspacesExtension extends Extension {
    enable() {
        this._indicator = new CivilIndicator(this.path);
        Main.panel.addToStatusArea('civil-workspaces', this._indicator);
    }

    disable() {
        if (this._indicator) {
            this._indicator.destroy();
            this._indicator = null;
        }
    }
}
