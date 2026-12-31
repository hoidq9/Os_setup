#!/usr/bin/env python3
"""
LUKS KeyVault — GUI (GTK4 + Libadwaita) & D-Bus Auto-Lock Monitor.

- Manages a LUKS2 container (a.img) holding the secret KeePassXC keyfile.
- Unlocks via FIDO2 (libcryptsetup-token-systemd-fido2.so) with recovery passphrase fallback.
- Monitors screen lock (Win+L / org.freedesktop.ScreenSaver.ActiveChanged) and
  lid close / suspend (org.freedesktop.login1.Manager.PrepareForSleep with delay inhibit).
- On lock/suspend: requests KeePassXC lock, then unmounts and closes the LUKS mapper.
- On screen unlock: raises this GUI window (via KWin script on KDE Wayland) with the
  FIDO2 unlock button ready.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

APP_ID = "io.github.luks_keyvault"
HELPER_PATH = "/usr/local/libexec/luks-keyvault-helper"
KWIN_RAISE_JS = os.path.expanduser("~/.local/bin/luks-keyvault-raise.js")
KWIN_SCRIPT_PLUGIN = "luks_keyvault_raise"

SNI_INTROSPECTION_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <method name="Activate">
      <arg type="i" name="x" direction="in"/>
      <arg type="i" name="y" direction="in"/>
    </method>
    <method name="SecondaryActivate">
      <arg type="i" name="x" direction="in"/>
      <arg type="i" name="y" direction="in"/>
    </method>
    <method name="ContextMenu">
      <arg type="i" name="x" direction="in"/>
      <arg type="i" name="y" direction="in"/>
    </method>
    <signal name="NewIcon"/>
    <signal name="NewTitle"/>
    <signal name="NewToolTip"/>
  </interface>
</node>
"""


class StatusNotifierTray:
    """Native KDE Plasma StatusNotifierItem tray icon over Session D-Bus (no extra deps)."""

    OBJECT_PATH = "/StatusNotifierItem"
    INTERFACE = "org.kde.StatusNotifierItem"

    def __init__(self, app: "KeyVaultApp", bus: Gio.DBusConnection):
        self.app = app
        self.bus = bus
        self.unlocked = False
        self.icon_name = "changes-prevent-symbolic"
        self.tooltip_title = "LUKS KeyVault"
        self.tooltip_body = "Mapper LUKS2 đang đóng — Click để mở GUI"
        self._reg_id = 0
        self._watcher_id = 0

        try:
            node_info = Gio.DBusNodeInfo.new_for_xml(SNI_INTROSPECTION_XML)
            iface_info = node_info.lookup_interface(self.INTERFACE)
            self._reg_id = self.bus.register_object(
                self.OBJECT_PATH,
                iface_info,
                self._handle_method_call,
                self._handle_get_property,
                None,
            )
            self._register_with_watcher()
            self._watcher_id = Gio.bus_watch_name_on_connection(
                self.bus,
                "org.kde.StatusNotifierWatcher",
                Gio.BusNameWatcherFlags.NONE,
                lambda *_: self._register_with_watcher(),
                None,
            )
            log("Đã tạo icon khay hệ thống KDE (StatusNotifierItem).")
        except Exception as exc:
            log(f"Không thể tạo icon khay hệ thống: {exc}")

    def _register_with_watcher(self) -> None:
        try:
            self.bus.call_sync(
                "org.kde.StatusNotifierWatcher",
                "/StatusNotifierWatcher",
                "org.kde.StatusNotifierWatcher",
                "RegisterStatusNotifierItem",
                GLib.Variant("(s)", [self.bus.get_unique_name()]),
                None,
                Gio.DBusCallFlags.NONE,
                1500,
                None,
            )
        except Exception:
            pass

    def _handle_method_call(self, _conn, _sender, _path, _iface, method_name, _params, invocation):
        if method_name == "Activate":
            GLib.idle_add(self.app.toggle_window)
        elif method_name == "SecondaryActivate":
            if self.unlocked:
                GLib.idle_add(lambda: (self.app.lock_vault("tray"), False)[1])
            else:
                GLib.idle_add(lambda: (self.app.present_window(), False)[1])
        elif method_name == "ContextMenu":
            GLib.idle_add(lambda: (self.app.present_window(), False)[1])
        invocation.return_value(None)

    def _handle_get_property(self, _conn, _sender, _path, _iface, prop_name):
        if prop_name == "Category":
            return GLib.Variant("s", "SystemServices")
        if prop_name == "Id":
            return GLib.Variant("s", "luks-keyvault")
        if prop_name == "Title":
            return GLib.Variant("s", "LUKS KeyVault")
        if prop_name == "Status":
            return GLib.Variant("s", "Active")
        if prop_name == "IconName":
            return GLib.Variant("s", self.icon_name)
        if prop_name == "ItemIsMenu":
            return GLib.Variant("b", False)
        if prop_name == "ToolTip":
            return GLib.Variant("(sa(iiay)ss)", (self.icon_name, [], self.tooltip_title, self.tooltip_body))
        return None

    def set_state(self, unlocked: bool) -> None:
        self.unlocked = unlocked
        new_icon = "changes-allow-symbolic" if unlocked else "changes-prevent-symbolic"
        new_body = (
            "LUKS2 đang mở — Click: hiện/ẩn • Click giữa: khóa ngay"
            if unlocked
            else "Mapper LUKS2 đang đóng — Click để mở bằng FIDO2"
        )
        changed = (new_icon != self.icon_name) or (new_body != self.tooltip_body)
        self.icon_name = new_icon
        self.tooltip_body = new_body
        if changed and self._reg_id:
            try:
                self.bus.emit_signal(None, self.OBJECT_PATH, self.INTERFACE, "NewIcon", None)
                self.bus.emit_signal(None, self.OBJECT_PATH, self.INTERFACE, "NewToolTip", None)
            except Exception:
                pass


def log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", file=sys.stderr, flush=True)


def get_keepassxc_cmd() -> list[str] | None:
    if shutil.which("keepassxc"):
        return ["keepassxc"]
    try:
        r = subprocess.run(
            ["flatpak", "info", "org.keepassxc.KeePassXC"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
        if r.returncode == 0:
            return ["flatpak", "run", "org.keepassxc.KeePassXC"]
    except Exception:
        pass
    return None


def keepassxc_pids() -> list[int]:
    result: list[int] = []
    try:
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            comm = Path(f"/proc/{entry}/comm")
            try:
                if comm.read_text(encoding="utf-8").strip() == "keepassxc":
                    status = Path(f"/proc/{entry}/status").read_text(encoding="utf-8")
                    uid_line = next((line for line in status.splitlines() if line.startswith("Uid:")), "")
                    state_line = next((line for line in status.splitlines() if line.startswith("State:")), "")
                    real_uid = int(uid_line.split()[1]) if uid_line else -1
                    state = state_line.split()[1] if state_line else ""
                    if real_uid == os.getuid() and state not in {"Z", "X"}:
                        result.append(int(entry))
            except OSError:
                continue
            except (ValueError, IndexError):
                continue
    except OSError:
        pass
    return result


def keepassxc_running() -> bool:
    return bool(keepassxc_pids())


def lock_keepassxc(session_bus: Gio.DBusConnection | None, reason: str) -> bool:
    """Ask KeePassXC to save and lock before the caller closes its process."""
    if not keepassxc_running():
        return True

    if session_bus is not None:
        try:
            session_bus.call_sync(
                "org.freedesktop.secrets",
                "/org/freedesktop/secrets",
                "org.freedesktop.Secret.Service",
                "Lock",
                GLib.Variant("(ao)", [["/org/freedesktop/secrets/aliases/default"]]),
                None,
                Gio.DBusCallFlags.NONE,
                1500,
                None,
            )
            log(f"[{reason}] Secret Service đã nhận yêu cầu Lock.")
            return True
        except Exception as exc:
            log(f"[{reason}] Secret Service Lock không khả dụng: {exc}")

    base_cmd = get_keepassxc_cmd()
    if base_cmd:
        try:
            proc = subprocess.run(
                base_cmd + ["--lock"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
            if proc.returncode == 0:
                log(f"[{reason}] KeePassXC --lock đã hoàn tất.")
                return True
            else:
                log(f"[{reason}] KeePassXC --lock trả mã {proc.returncode}.")
        except Exception as exc:
            log(f"[{reason}] Lỗi chạy keepassxc --lock: {exc}")
    return False


def terminate_keepassxc(reason: str) -> bool:
    """Stop this user's KeePassXC process after its lock request."""
    pids = keepassxc_pids()
    if not pids:
        return True
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except OSError as exc:
            log(f"[{reason}] Không gửi được SIGTERM tới KeePassXC PID {pid}: {exc}")
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline and keepassxc_pids():
        time.sleep(0.1)
    for pid in keepassxc_pids():
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError as exc:
            log(f"[{reason}] Không gửi được SIGKILL tới KeePassXC PID {pid}: {exc}")
    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline and keepassxc_pids():
        time.sleep(0.05)
    return not keepassxc_pids()


def find_terminal_cmd() -> list[str] | None:
    for term, args in [
        ("konsole", ["-e"]),
        ("ptyxis", ["--"]),
        ("gnome-terminal", ["--"]),
        ("kitty", []),
        ("xterm", ["-e"]),
    ]:
        if shutil.which(term):
            return [term] + args
    return None


def call_helper(args: list[str], stdin_data: bytes | None = None, timeout: int = 90) -> dict:
    cmd = ["pkexec", HELPER_PATH] + args
    if not Path(HELPER_PATH).exists():
        return {
            "ok": False,
            "error": f"Chưa cài đặt helper ({HELPER_PATH}). Hãy chạy ./install.sh trước.",
        }
    try:
        proc = subprocess.run(
            cmd,
            input=stdin_data,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Quá thời gian chờ (timeout)."}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}

    out = proc.stdout.decode("utf-8", errors="replace").strip()
    err = proc.stderr.decode("utf-8", errors="replace").strip()

    if out:
        for line in reversed(out.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    return json.loads(line)
                except json.JSONDecodeError:
                    pass

    return {
        "ok": False,
        "error": err or out or f"Lệnh thất bại (mã thoát {proc.returncode}).",
    }


def close_vault(session_bus: Gio.DBusConnection | None, reason: str) -> dict:
    """Lock and stop KeePassXC, then close the mapper with one recovery retry."""
    if not lock_keepassxc(session_bus, reason):
        log(f"[{reason}] Không gửi được yêu cầu khóa tới KeePassXC.")
    if not terminate_keepassxc(reason):
        return {"ok": False, "error": "KeePassXC vẫn còn chạy; chưa đóng LUKS mapper."}
    time.sleep(0.35)
    status = call_helper(["lock"], timeout=25)
    if not status.get("ok"):
        log(f"[{reason}] Lần đóng đầu thất bại ({status.get('error')}); dừng KeePassXC và thử lại.")
        if not terminate_keepassxc(reason):
            return status
        time.sleep(0.25)
        status = call_helper(["lock"], timeout=25)
    return status


def run_stop_hook() -> int:
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    except Exception:
        bus = None
    status = close_vault(bus, "systemd-stop-hook")
    log(f"[systemd-stop-hook] Kết quả: ok={status.get('ok')} {status.get('message', status.get('error', ''))}")
    return 0 if status.get("ok") else 1


def is_screen_locked(session_bus: Gio.DBusConnection | None) -> bool:
    if session_bus is None:
        return False
    try:
        ret = session_bus.call_sync(
            "org.freedesktop.ScreenSaver",
            "/ScreenSaver",
            "org.freedesktop.ScreenSaver",
            "GetActive",
            None,
            GLib.VariantType("(b)"),
            Gio.DBusCallFlags.NONE,
            1000,
            None,
        )
        return bool(ret.unpack()[0])
    except Exception:
        return False


def raise_window_via_kwin(session_bus: Gio.DBusConnection | None) -> bool:
    """Use KWin 6 /Scripting D-Bus API to un-minimize, raise and focus our window on Wayland."""
    if session_bus is None or not Path(KWIN_RAISE_JS).exists():
        return False
    try:
        try:
            session_bus.call_sync(
                "org.kde.KWin",
                "/Scripting",
                "org.kde.kwin.Scripting",
                "unloadScript",
                GLib.Variant("(s)", [KWIN_SCRIPT_PLUGIN]),
                GLib.VariantType("(b)"),
                Gio.DBusCallFlags.NONE,
                1000,
                None,
            )
        except Exception:
            pass

        ret = session_bus.call_sync(
            "org.kde.KWin",
            "/Scripting",
            "org.kde.kwin.Scripting",
            "loadScript",
            GLib.Variant("(ss)", [KWIN_RAISE_JS, KWIN_SCRIPT_PLUGIN]),
            GLib.VariantType("(i)"),
            Gio.DBusCallFlags.NONE,
            1500,
            None,
        )
        script_id = int(ret.unpack()[0])
        if script_id < 0:
            return False
        try:
            session_bus.call_sync(
                "org.kde.KWin",
                f"/Scripting/Script{script_id}",
                "org.kde.kwin.Script",
                "run",
                None,
                None,
                Gio.DBusCallFlags.NONE,
                1500,
                None,
            )
        finally:
            try:
                session_bus.call_sync(
                    "org.kde.KWin",
                    "/Scripting",
                    "org.kde.kwin.Scripting",
                    "unloadScript",
                    GLib.Variant("(s)", [KWIN_SCRIPT_PLUGIN]),
                    GLib.VariantType("(b)"),
                    Gio.DBusCallFlags.NONE,
                    1000,
                    None,
                )
            except Exception:
                pass
        return True
    except Exception as exc:
        log(f"Không thể gọi KWin script để nâng cửa sổ: {exc}")
        return False


class KeyVaultWindow(Adw.ApplicationWindow):
    def __init__(self, app: "KeyVaultApp"):
        super().__init__(application=app, title="LUKS KeyVault")
        self.app = app
        self.set_default_size(520, 620)
        self.set_resizable(True)
        self.connect("close-request", self._on_close_request)

        self.last_status: dict = {}
        self.busy = False

        # Outer layout
        toolbar_view = Adw.ToolbarView()
        self.set_content(toolbar_view)

        header = Adw.HeaderBar()
        refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Làm mới trạng thái")
        refresh_btn.connect("clicked", lambda *_: self.app.refresh_status())
        header.pack_end(refresh_btn)
        toolbar_view.add_top_bar(header)

        # Banner for transient feedback
        self.banner = Adw.Banner()
        self.banner.set_button_label("Đóng")
        self.banner.connect("button-clicked", lambda *_: self.banner.set_revealed(False))
        toolbar_view.add_top_bar(self.banner)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        toolbar_view.set_content(scroll)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(480)
        clamp.set_margin_top(16)
        clamp.set_margin_bottom(24)
        clamp.set_margin_start(16)
        clamp.set_margin_end(16)
        scroll.set_child(clamp)

        main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        clamp.set_child(main_box)

        # Hero status area
        self.status_icon = Gtk.Image.new_from_icon_name("changes-prevent-symbolic")
        self.status_icon.set_pixel_size(64)
        self.status_icon.add_css_class("dim-label")
        main_box.append(self.status_icon)

        self.status_title = Gtk.Label(label="Đang kiểm tra trạng thái...")
        self.status_title.add_css_class("title-1")
        self.status_title.set_wrap(True)
        self.status_title.set_justify(Gtk.Justification.CENTER)
        main_box.append(self.status_title)

        self.status_subtitle = Gtk.Label(label="Đang đọc trạng thái LUKS2 container...")
        self.status_subtitle.add_css_class("dim-label")
        self.status_subtitle.set_wrap(True)
        self.status_subtitle.set_justify(Gtk.Justification.CENTER)
        main_box.append(self.status_subtitle)

        # Spinner
        self.spinner = Gtk.Spinner()
        self.spinner.set_halign(Gtk.Align.CENTER)
        self.spinner.set_visible(False)
        main_box.append(self.spinner)

        # Primary action button
        btn_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        btn_box.set_margin_top(4)
        main_box.append(btn_box)

        self.unlock_fido2_btn = Gtk.Button(label="Mở khóa bằng FIDO2")
        self.unlock_fido2_btn.add_css_class("suggested-action")
        self.unlock_fido2_btn.add_css_class("pill")
        self.unlock_fido2_btn.set_size_request(-1, 48)
        self.unlock_fido2_btn.connect("clicked", lambda *_: self.app.unlock_fido2())
        btn_box.append(self.unlock_fido2_btn)

        self.lock_btn = Gtk.Button(label="Đóng hẳn LUKS2 ngay")
        self.lock_btn.add_css_class("destructive-action")
        self.lock_btn.add_css_class("pill")
        self.lock_btn.set_size_request(-1, 44)
        self.lock_btn.connect("clicked", lambda *_: self.app.lock_vault("manual"))
        btn_box.append(self.lock_btn)

        secondary_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        secondary_row.set_homogeneous(True)
        btn_box.append(secondary_row)

        self.open_keepass_btn = Gtk.Button(label="Mở KeePassXC")
        self.open_keepass_btn.connect("clicked", lambda *_: self.app.launch_keepassxc())
        secondary_row.append(self.open_keepass_btn)

        self.unlock_pw_btn = Gtk.Button(label="Mở bằng mật khẩu")
        self.unlock_pw_btn.connect("clicked", lambda *_: self.show_passphrase_dialog())
        secondary_row.append(self.unlock_pw_btn)

        # Info group
        info_group = Adw.PreferencesGroup(title="Thông tin Vault")
        main_box.append(info_group)

        self.row_img = Adw.ActionRow(title="File ảnh LUKS2", subtitle="—")
        info_group.add(self.row_img)

        self.row_mount = Adw.ActionRow(title="Thư mục mount (lưu keyfile KeePassXC)", subtitle="—")
        self.copy_mount_btn = Gtk.Button(
            icon_name="edit-copy-symbolic",
            valign=Gtk.Align.CENTER,
            tooltip_text="Sao chép đường dẫn thư mục mount",
        )
        self.copy_mount_btn.add_css_class("flat")
        self.copy_mount_btn.connect("clicked", self._on_copy_mount)
        self.row_mount.add_suffix(self.copy_mount_btn)
        info_group.add(self.row_mount)

        self.row_fido2 = Adw.ActionRow(title="Khóa FIDO2", subtitle="—")
        info_group.add(self.row_fido2)

        # Settings / Auto-lock group
        auto_group = Adw.PreferencesGroup(title="Khóa tự động khi khóa màn hình / suspend")
        main_box.append(auto_group)

        self.row_monitor = Adw.ActionRow(
            title="Theo dõi khóa màn hình & đóng nắp",
            subtitle="Đang kiểm tra trạng thái monitor...",
        )
        monitor_icon = Gtk.Image.new_from_icon_name("security-high-symbolic")
        self.row_monitor.add_prefix(monitor_icon)
        auto_group.add(self.row_monitor)

        self.auto_open_kp_switch = Adw.SwitchRow(
            title="Tự mở KeePassXC sau khi mở khóa",
            subtitle="Tự hiện KeePassXC ngay sau khi FIDO2 mở thành công",
        )
        self.auto_open_kp_switch.set_active(True)
        auto_group.add(self.auto_open_kp_switch)

        self.auto_hide_switch = Adw.SwitchRow(
            title="Tự ẩn sau khi mở khóa FIDO2",
            subtitle="Nhường màn hình cho KeePassXC, vẫn chạy nền canh Win+L & đóng nắp",
        )
        self.auto_hide_switch.set_active(True)
        auto_group.add(self.auto_hide_switch)

        # Setup group
        setup_group = Adw.PreferencesGroup(title="Thiết lập ban đầu")
        main_box.append(setup_group)

        self.row_init = Adw.ActionRow(
            title="Tạo a.img (LUKS2) mới",
            subtitle="Tạo container trống (ext4) để GUI KeePassXC tự lưu keyfile",
        )
        init_btn = Gtk.Button(label="Tạo...", valign=Gtk.Align.CENTER)
        init_btn.connect("clicked", lambda *_: self.show_init_dialog())
        self.row_init.add_suffix(init_btn)
        setup_group.add(self.row_init)

        self.row_enroll = Adw.ActionRow(
            title="Đăng ký khóa FIDO2",
            subtitle="Gắn YubiKey / FIDO2 vào a.img bằng systemd-cryptenroll",
        )
        enroll_btn = Gtk.Button(label="Đăng ký...", valign=Gtk.Align.CENTER)
        enroll_btn.connect("clicked", lambda *_: self.show_enroll_dialog())
        self.row_enroll.add_suffix(enroll_btn)
        setup_group.add(self.row_enroll)

    def _on_close_request(self, *_args) -> bool:
        # Hide instead of quitting so D-Bus lock/unlock monitor keeps running
        self.set_visible(False)
        return True

    def _on_copy_mount(self, *_args) -> None:
        mp = self.last_status.get("mount_point")
        if not mp:
            return
        clipboard = Gdk.Display.get_default().get_clipboard()
        clipboard.set(mp)
        self.show_banner("Đã sao chép đường dẫn thư mục mount vào clipboard.")

    def show_banner(self, text: str) -> None:
        self.banner.set_title(text)
        self.banner.set_revealed(True)

    def set_busy(self, busy: bool, message: str | None = None) -> None:
        self.busy = busy
        self.spinner.set_visible(busy)
        if busy:
            self.spinner.start()
        else:
            self.spinner.stop()
        self.unlock_fido2_btn.set_sensitive(not busy)
        self.lock_btn.set_sensitive(not busy)
        self.unlock_pw_btn.set_sensitive(not busy)
        if message:
            self.status_subtitle.set_text(message)

    def update_status(self, st: dict) -> None:
        self.last_status = st
        if not st.get("ok"):
            self.status_icon.set_from_icon_name("dialog-warning-symbolic")
            self.status_title.set_text("Chưa sẵn sàng")
            self.status_subtitle.set_text(st.get("error", "Không đọc được trạng thái."))
            self.unlock_fido2_btn.set_sensitive(False)
            self.lock_btn.set_sensitive(False)
            return

        img_exists = st.get("image_exists", False)
        mounted = st.get("mounted", False)
        mapper_open = st.get("mapper_open", False)
        fido2 = st.get("fido2_enrolled", False)

        self.row_img.set_subtitle(st.get("image_path", "—"))
        self.row_mount.set_subtitle(st.get("mount_point", "—"))
        self.row_fido2.set_subtitle("Đã đăng ký" if fido2 else "Chưa đăng ký")

        if not img_exists:
            self.status_icon.set_from_icon_name("drive-harddisk-symbolic")
            self.status_title.set_text("Chưa tạo a.img")
            self.status_subtitle.set_text("Nhấn 'Tạo...' ở mục Thiết lập ban đầu bên dưới.")
            self.unlock_fido2_btn.set_visible(False)
            self.lock_btn.set_visible(False)
            self.unlock_pw_btn.set_sensitive(False)
            self.open_keepass_btn.set_sensitive(False)
        elif st.get("mount_conflict"):
            self.status_icon.set_from_icon_name("dialog-warning-symbolic")
            self.status_title.set_text("Mount point đang được sử dụng")
            self.status_subtitle.set_text("Vault không được mount vì filesystem tại mount point không khớp mapper LUKS.")
            self.unlock_fido2_btn.set_visible(False)
            self.unlock_fido2_btn.set_sensitive(False)
            self.lock_btn.set_visible(mapper_open)
            self.lock_btn.set_sensitive(mapper_open)
            self.unlock_pw_btn.set_sensitive(False)
            self.open_keepass_btn.set_sensitive(False)
        elif mounted and mapper_open:
            self.status_icon.set_from_icon_name("changes-allow-symbolic")
            self.status_icon.remove_css_class("dim-label")
            self.status_icon.add_css_class("success")
            self.status_title.set_text("LUKS2 đang mở")
            self.status_subtitle.set_text("Vault đang mở. Ứng dụng sẽ yêu cầu khóa khi nhận sự kiện khóa màn hình hoặc suspend.")
            self.unlock_fido2_btn.set_visible(False)
            self.lock_btn.set_visible(True)
            self.lock_btn.set_sensitive(True)
            self.unlock_pw_btn.set_sensitive(False)
            self.open_keepass_btn.set_sensitive(True)
        elif mapper_open:
            self.status_icon.set_from_icon_name("dialog-warning-symbolic")
            self.status_title.set_text("Mapper mở nhưng vault chưa mount")
            self.status_subtitle.set_text("Khóa vẫn nằm trong mapper. Thử mở vault để mount hoặc khóa mapper ngay.")
            self.unlock_fido2_btn.set_visible(True)
            self.unlock_fido2_btn.set_sensitive(fido2)
            self.lock_btn.set_visible(True)
            self.lock_btn.set_sensitive(True)
            self.unlock_pw_btn.set_sensitive(True)
            self.open_keepass_btn.set_sensitive(False)
        elif mounted:
            self.status_icon.set_from_icon_name("dialog-warning-symbolic")
            self.status_title.set_text("Mount còn tồn tại nhưng mapper không thấy")
            self.status_subtitle.set_text("Hãy chạy khóa vault để tháo mount còn sót.")
            self.unlock_fido2_btn.set_visible(False)
            self.unlock_fido2_btn.set_sensitive(False)
            self.lock_btn.set_visible(True)
            self.lock_btn.set_sensitive(True)
            self.unlock_pw_btn.set_sensitive(False)
            self.open_keepass_btn.set_sensitive(False)
        else:
            self.status_icon.set_from_icon_name("changes-prevent-symbolic")
            self.status_icon.remove_css_class("success")
            self.status_icon.add_css_class("dim-label")
            self.status_title.set_text("Mapper LUKS2 đang đóng")
            self.status_subtitle.set_text(
                "Mapper đã đóng. Nhấn nút bên dưới và chạm khóa FIDO2 để mở."
                if fido2
                else "Hãy đăng ký khóa FIDO2 hoặc dùng mật khẩu khôi phục để mở."
            )
            self.unlock_fido2_btn.set_visible(True)
            self.unlock_fido2_btn.set_sensitive(fido2)
            self.lock_btn.set_visible(False)
            self.unlock_pw_btn.set_sensitive(True)
            self.open_keepass_btn.set_sensitive(False)

    def show_passphrase_dialog(self) -> None:
        dialog = Adw.MessageDialog(
            transient_for=self,
            heading="Mở khóa bằng mật khẩu khôi phục",
            body="Nhập mật khẩu khôi phục LUKS2 của file a.img:",
        )
        entry = Gtk.PasswordEntry()
        entry.set_show_peek_icon(True)
        entry.set_margin_top(8)
        dialog.set_extra_child(entry)
        dialog.add_response("cancel", "Hủy")
        dialog.add_response("unlock", "Mở khóa")
        dialog.set_response_appearance("unlock", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("unlock")

        def on_resp(_dlg, response: str):
            if response == "unlock":
                pw = entry.get_text()
                entry.set_text("")
                if pw:
                    self.app.unlock_passphrase(pw)

        dialog.connect("response", on_resp)
        dialog.present()

    def show_init_dialog(self) -> None:
        dialog = Adw.MessageDialog(
            transient_for=self,
            heading="Tạo a.img (LUKS2) mới",
            body="Đặt mật khẩu khôi phục (dùng khi mất khóa FIDO2 hoặc để đăng ký FIDO2 lần đầu).",
        )
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_top(8)

        pw1 = Gtk.PasswordEntry(placeholder_text="Mật khẩu khôi phục (tối thiểu 12 ký tự)")
        pw1.set_show_peek_icon(True)
        pw2 = Gtk.PasswordEntry(placeholder_text="Nhập lại mật khẩu khôi phục")
        pw2.set_show_peek_icon(True)
        box.append(pw1)
        box.append(pw2)

        size_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        size_lbl = Gtk.Label(label="Kích thước (MB):", hexpand=True, halign=Gtk.Align.START)
        size_spin = Gtk.SpinButton.new_with_range(32, 1024, 16)
        size_spin.set_value(32)
        size_row.append(size_lbl)
        size_row.append(size_spin)
        box.append(size_row)

        dialog.set_extra_child(box)
        dialog.add_response("cancel", "Hủy")
        dialog.add_response("create", "Tạo Vault")
        dialog.set_response_appearance("create", Adw.ResponseAppearance.SUGGESTED)

        def on_resp(_dlg, response: str):
            if response != "create":
                return
            p1, p2 = pw1.get_text(), pw2.get_text()
            pw1.set_text("")
            pw2.set_text("")
            if len(p1.encode("utf-8")) < 12:
                self.show_banner("Mật khẩu khôi phục phải có ít nhất 12 byte.")
                return
            if p1 != p2:
                self.show_banner("Hai mật khẩu không khớp.")
                return
            self.app.init_vault(int(size_spin.get_value()), p1)

        dialog.connect("response", on_resp)
        dialog.present()

    def show_enroll_dialog(self) -> None:
        dialog = Adw.MessageDialog(
            transient_for=self,
            heading="Đăng ký khóa FIDO2",
            body="Cắm khóa FIDO2 (YubiKey...) rồi chọn chế độ xác thực.\nĐồng bộ cờ systemd-cryptenroll với unlock_luks.sh (không động tới dracut/UKI).",
        )
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_top(8)

        dev_entry = Gtk.Entry(placeholder_text="Thiết bị FIDO2 (mặc định: auto, ví dụ /dev/hidraw0)")
        box.append(dev_entry)

        check_pin = Gtk.CheckButton(label="Yêu cầu mã PIN FIDO2 (khuyến nghị)")
        check_pin.set_active(True)
        check_uv = Gtk.CheckButton(label="Yêu cầu User Verification (PIN/sinh trắc)")
        check_uv.set_active(True)
        check_wipe = Gtk.CheckButton(label="Xóa slot FIDO2 cũ trước khi đăng ký mới (--wipe-slot=fido2)")
        box.append(check_pin)
        box.append(check_uv)
        box.append(check_wipe)

        dialog.set_extra_child(box)
        dialog.add_response("cancel", "Hủy")
        dialog.add_response("enroll", "Mở terminal đăng ký")
        dialog.set_response_appearance("enroll", Adw.ResponseAppearance.SUGGESTED)

        def on_resp(_dlg, response: str):
            if response == "enroll":
                dev = dev_entry.get_text().strip() or "auto"
                self.app.enroll_fido2_in_terminal(
                    dev,
                    check_pin.get_active(),
                    check_uv.get_active(),
                    check_wipe.get_active(),
                )

        dialog.connect("response", on_resp)
        dialog.present()


class KeyVaultApp(Adw.Application):
    def __init__(self, start_hidden: bool = False, smart_autostart: bool = False):
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.FLAGS_NONE,
        )
        self.start_hidden = start_hidden
        self.smart_autostart = smart_autostart
        self.window: KeyVaultWindow | None = None
        self.session_bus: Gio.DBusConnection | None = None
        self.system_bus: Gio.DBusConnection | None = None
        self.tray: StatusNotifierTray | None = None
        self.inhibit_fd: int | None = None
        self._monitors_started = False
        self._lock_busy = threading.Lock()
        self._logout_done = False
        self._last_lock_ts = 0.0
        self._last_unlock_ts = 0.0
        self.hold()  # Keep alive for D-Bus lock/unlock monitoring even when window is hidden

    def do_shutdown(self):
        self._sync_lock_on_exit("app-shutdown")
        Adw.Application.do_shutdown(self)

    def _sync_lock_on_exit(self, reason: str) -> None:
        if self._logout_done:
            return
        self._logout_done = True
        log(f"[{reason}] Đang khóa KeePassXC và đóng hẳn LUKS2 trước khi thoát phiên...")
        with self._lock_busy:
            try:
                st = close_vault(self.session_bus, reason)
            except Exception as exc:
                log(f"[{reason}] Lỗi khóa KeePassXC/vault: {exc}")
                st = {"ok": False, "error": str(exc)}
            log(f"[{reason}] Kết quả đóng LUKS2: ok={st.get('ok')} {st.get('message', st.get('error', ''))}")
            if st.get("ok"):
                self._release_sleep_inhibit()

    def _on_unix_termination(self, sig_name: str) -> bool:
        self._sync_lock_on_exit(f"logout:{sig_name}")
        self.quit()
        return False

    def do_activate(self):
        if self.window is None:
            self.window = KeyVaultWindow(self)
        if not self._monitors_started:
            self._monitors_started = True
            self._setup_dbus_monitors()
        if self.smart_autostart:
            self.smart_autostart = False
            threading.Thread(target=self._autostart_check_worker, daemon=True).start()
            return
        self.refresh_status()
        if not self.start_hidden:
            self.present_window()
        else:
            self.start_hidden = False

    def _autostart_check_worker(self) -> None:
        # Chờ ngắn cho desktop/KWin ổn định sau khi đăng nhập
        time.sleep(0.8)
        st = call_helper(["status"], timeout=15)
        GLib.idle_add(self._apply_status, st, None)
        # Chỉ tự hiện cửa sổ nếu a.img đang khóa (hoặc chưa cấu hình)
        if st.get("ok") and st.get("mounted") and st.get("mapper_open"):
            return
        GLib.idle_add(self.present_window)
        for wait_sec in (0.3, 0.5):
            time.sleep(wait_sec)
            raise_window_via_kwin(self.session_bus)

    def present_window(self) -> None:
        if self.window is None:
            self.window = KeyVaultWindow(self)
        self.window.set_visible(True)
        self.window.present()
        GLib.timeout_add(120, lambda: (raise_window_via_kwin(self.session_bus), False)[1])

    def toggle_window(self) -> bool:
        if self.window is not None and self.window.get_visible():
            self.window.set_visible(False)
        else:
            self.refresh_status()
            self.present_window()
        return False

    # ---- D-Bus auto-lock / auto-unlock monitoring ----
    def _setup_dbus_monitors(self) -> None:
        try:
            self.session_bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            self.session_bus.signal_subscribe(
                "org.freedesktop.ScreenSaver",
                "org.freedesktop.ScreenSaver",
                "ActiveChanged",
                None,
                None,
                Gio.DBusSignalFlags.NONE,
                self._on_screensaver_changed,
                None,
            )
            log("Đã đăng ký theo dõi ScreenSaver.ActiveChanged (Win+L).")
            if self.window:
                self.window.row_monitor.set_subtitle("Theo dõi khóa màn hình đang hoạt động")
            self.tray = StatusNotifierTray(self, self.session_bus)
        except Exception as exc:
            log(f"Không thể kết nối Session D-Bus: {exc}")
            if self.window:
                self.window.row_monitor.set_subtitle("Không theo dõi được khóa màn hình; vault không tự khóa khi Win+L")

        try:
            self.system_bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            self.system_bus.signal_subscribe(
                "org.freedesktop.login1",
                "org.freedesktop.login1.Manager",
                "PrepareForSleep",
                "/org/freedesktop/login1",
                None,
                Gio.DBusSignalFlags.NONE,
                self._on_prepare_for_sleep,
                None,
            )
            self.system_bus.signal_subscribe(
                "org.freedesktop.login1",
                "org.freedesktop.login1.Manager",
                "PrepareForShutdown",
                "/org/freedesktop/login1",
                None,
                Gio.DBusSignalFlags.NONE,
                self._on_prepare_for_shutdown,
                None,
            )
            self._acquire_sleep_inhibit()
            log("Đã đăng ký theo dõi login1.PrepareForSleep & PrepareForShutdown.")
            if self.window:
                self.window.row_monitor.set_subtitle("Theo dõi khóa màn hình và sleep đang hoạt động")
        except Exception as exc:
            log(f"Không thể kết nối System D-Bus: {exc}")
            if self.window:
                self.window.row_monitor.set_subtitle("Không theo dõi được sleep; kiểm tra nhật ký ứng dụng")

        # Bắt tín hiệu logout / kết thúc phiên (SIGTERM, SIGHUP, SIGINT)
        for sig, name in (
            (signal.SIGTERM, "SIGTERM"),
            (signal.SIGHUP, "SIGHUP"),
            (signal.SIGINT, "SIGINT"),
        ):
            try:
                GLib.unix_signal_add(GLib.PRIORITY_HIGH, sig, self._on_unix_termination, name)
            except Exception as exc:
                log(f"Không thể đăng ký signal {name}: {exc}")

    def _acquire_sleep_inhibit(self) -> None:
        if self.system_bus is None or self.inhibit_fd is not None:
            return
        try:
            result, fd_list = self.system_bus.call_with_unix_fd_list_sync(
                "org.freedesktop.login1",
                "/org/freedesktop/login1",
                "org.freedesktop.login1.Manager",
                "Inhibit",
                GLib.Variant("(ssss)", ("sleep", "LUKS KeyVault", "Đóng LUKS2 trước khi ngủ", "delay")),
                GLib.VariantType("(h)"),
                Gio.DBusCallFlags.NONE,
                3000,
                None,
                None,
            )
            idx = int(result.unpack()[0])
            fds = fd_list.steal_fds() if fd_list is not None else []
            chosen = None
            for i, fd in enumerate(fds):
                if i == idx:
                    chosen = fd
                else:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            if chosen is not None:
                self.inhibit_fd = chosen
                log(f"Đã giữ systemd sleep delay inhibit fd={self.inhibit_fd}.")
        except Exception as exc:
            log(f"Không thể giữ sleep inhibit lock: {exc}")

    def _release_sleep_inhibit(self) -> None:
        if self.inhibit_fd is not None:
            try:
                os.close(self.inhibit_fd)
            except OSError:
                pass
            self.inhibit_fd = None

    def _on_screensaver_changed(self, _conn, _sender, _path, _iface, _signal, params, _data):
        active = bool(params.unpack()[0])
        if active:
            now = time.monotonic()
            if (now - self._last_lock_ts) < 1.5:
                return
            self._last_lock_ts = now
            log("ScreenSaver ActiveChanged(True) → Khóa KeePassXC & đóng LUKS2.")
            threading.Thread(target=self._do_emergency_lock, args=("screen-lock", False), daemon=True).start()
        else:
            now = time.monotonic()
            if (now - self._last_unlock_ts) < 2.5:
                return
            self._last_unlock_ts = now
            log("ScreenSaver ActiveChanged(False) → Đợi KScreenLocker đóng rồi hiện GUI mở khóa FIDO2.")
            threading.Thread(target=self._on_screen_unlocked_worker, daemon=True).start()

    def _on_prepare_for_sleep(self, _conn, _sender, _path, _iface, _signal, params, _data):
        going_to_sleep = bool(params.unpack()[0])
        if going_to_sleep:
            log("PrepareForSleep(True) → Khóa KeePassXC & đóng LUKS2 trước khi suspend.")
            threading.Thread(target=self._do_emergency_lock, args=("suspend", True), daemon=True).start()
        else:
            log("PrepareForSleep(False) → Thức dậy từ suspend, giữ lại inhibit lock.")
            self._acquire_sleep_inhibit()
            GLib.idle_add(self.refresh_status)

    def _on_prepare_for_shutdown(self, _conn, _sender, _path, _iface, _signal, params, _data):
        going_down = bool(params.unpack()[0])
        if going_down:
            log("PrepareForShutdown(True) → Khóa KeePassXC & đóng hẳn LUKS2.")
            threading.Thread(target=self._sync_lock_on_exit, args=("prepare-shutdown",), daemon=True).start()

    def _on_screen_unlocked_worker(self) -> None:
        # Đợi KScreenLocker đóng hẳn lớp khóa trên Wayland để KWin nhận focus chuẩn
        time.sleep(0.4)
        if is_screen_locked(self.session_bus):
            return
        st = call_helper(["status"], timeout=15)
        GLib.idle_add(self._apply_status, st, None)
        # Giống ram-guard: chỉ hiện cửa sổ khi vault đang khóa
        if st.get("ok") and st.get("mounted") and st.get("mapper_open"):
            return
        GLib.idle_add(self.present_window)
        for wait_sec in (0.3, 0.5):
            time.sleep(wait_sec)
            if is_screen_locked(self.session_bus):
                return
            raise_window_via_kwin(self.session_bus)

    def _do_emergency_lock(self, reason: str, release_inhibit: bool) -> None:
        with self._lock_busy:
            st = close_vault(self.session_bus, reason)
            log(f"[{reason}] Kết quả đóng LUKS2: ok={st.get('ok')} {st.get('message', st.get('error', ''))}")
            GLib.idle_add(self._apply_status, st, None)
            if release_inhibit and st.get("ok"):
                self._release_sleep_inhibit()
            elif release_inhibit:
                log(f"[{reason}] Giữ sleep inhibit vì vault chưa đóng hoàn toàn.")

    # ---- Actions ----
    def _apply_status(self, st: dict, banner_msg: str | None = None) -> bool:
        if self.window:
            self.window.set_busy(False)
            self.window.update_status(st)
            if banner_msg:
                self.window.show_banner(banner_msg)
        if self.tray and st.get("ok"):
            self.tray.set_state(bool(st.get("mounted") and st.get("mapper_open")))
        return False

    def refresh_status(self) -> None:
        def worker():
            st = call_helper(["status"], timeout=15)
            GLib.idle_add(self._apply_status, st, None)

        threading.Thread(target=worker, daemon=True).start()

    def unlock_fido2(self) -> None:
        if self.window:
            self.window.set_busy(True, "Hãy chạm vào khóa FIDO2 (đèn nhấp nháy)...")

        def worker():
            st = call_helper(["unlock", "--method", "fido2"], timeout=90)
            msg = st.get("message") if st.get("ok") else st.get("error")
            GLib.idle_add(self._apply_status, st, msg)
            if st.get("ok") and self.window:
                if self.window.auto_open_kp_switch.get_active():
                    GLib.idle_add(self.launch_keepassxc)
                if self.window.auto_hide_switch.get_active():
                    GLib.timeout_add(450, lambda: (self.window.set_visible(False), False)[1])

        threading.Thread(target=worker, daemon=True).start()

    def unlock_passphrase(self, password: str) -> None:
        if self.window:
            self.window.set_busy(True, "Đang mở khóa bằng mật khẩu khôi phục...")

        def worker():
            secret = bytearray((password + "\n").encode("utf-8"))
            try:
                st = call_helper(
                    ["unlock", "--method", "passphrase"],
                    stdin_data=bytes(secret),
                    timeout=60,
                )
            finally:
                for i in range(len(secret)):
                    secret[i] = 0
            msg = st.get("message") if st.get("ok") else st.get("error")
            GLib.idle_add(self._apply_status, st, msg)
            if st.get("ok") and self.window and self.window.auto_open_kp_switch.get_active():
                GLib.idle_add(self.launch_keepassxc)

        threading.Thread(target=worker, daemon=True).start()

    def lock_vault(self, reason: str = "manual") -> None:
        if self.window:
            self.window.set_busy(True, "Đang khóa KeePassXC và đóng hẳn LUKS2...")

        def worker():
            st = close_vault(self.session_bus, reason)
            msg = st.get("message") if st.get("ok") else st.get("error")
            GLib.idle_add(self._apply_status, st, msg)

        threading.Thread(target=worker, daemon=True).start()

    def init_vault(self, size_mb: int, recovery_pw: str) -> None:
        if self.window:
            self.window.set_busy(True, "Đang tạo a.img (LUKS2)...")

        def worker():
            args = ["init", "--size-mb", str(size_mb)]
            secret = bytearray((recovery_pw + "\n").encode("utf-8"))
            try:
                st = call_helper(args, stdin_data=bytes(secret), timeout=120)
            finally:
                for i in range(len(secret)):
                    secret[i] = 0
            msg = st.get("message") if st.get("ok") else st.get("error")
            GLib.idle_add(self._apply_status, st, msg)

        threading.Thread(target=worker, daemon=True).start()

    def enroll_fido2_in_terminal(
        self,
        device: str,
        with_pin: bool,
        with_uv: bool,
        wipe_old: bool,
    ) -> None:
        img = (self.window.last_status.get("image_path") if self.window else None) or ""
        if not img:
            if self.window:
                self.window.show_banner("Không tìm thấy đường dẫn a.img.")
            return
        term = find_terminal_cmd()
        if not term:
            if self.window:
                self.window.show_banner("Không tìm thấy terminal (konsole/gnome-terminal).")
            return
        pin_flag = "yes" if with_pin else "no"
        uv_flag = "yes" if with_uv else "no"

        def worker():
            try:
                if wipe_old:
                    wipe = subprocess.run(
                        term + ["pkexec", "systemd-cryptenroll", "--wipe-slot=fido2", img],
                        timeout=300,
                    )
                    if wipe.returncode != 0:
                        GLib.idle_add(self.window.show_banner, "Không xóa được slot FIDO2 cũ; đã dừng đăng ký.")
                        return
                enroll_cmd = [
                    "pkexec", "systemd-cryptenroll",
                    f"--fido2-device={device or 'auto'}",
                    f"--fido2-with-client-pin={pin_flag}",
                    f"--fido2-with-user-verification={uv_flag}",
                    "--fido2-with-user-presence=yes",
                    img,
                ]
                result = subprocess.run(term + enroll_cmd, timeout=300)
                if result.returncode != 0 and self.window:
                    GLib.idle_add(self.window.show_banner, "Đăng ký FIDO2 thất bại.")
            except Exception as exc:
                if self.window:
                    GLib.idle_add(self.window.show_banner, f"Lỗi đăng ký FIDO2: {exc}")
            GLib.idle_add(self.refresh_status)

        threading.Thread(target=worker, daemon=True).start()

    def launch_keepassxc(self) -> None:
        cmd = get_keepassxc_cmd()
        if not cmd:
            if self.window:
                self.window.show_banner("Không tìm thấy KeePassXC.")
            return
        try:
            subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception as exc:
            if self.window:
                self.window.show_banner(f"Không mở được KeePassXC: {exc}")


def main() -> None:
    if "--stop-hook" in sys.argv:
        sys.exit(run_stop_hook())
    start_hidden = "--background" in sys.argv
    if start_hidden:
        sys.argv.remove("--background")
    smart_autostart = "--autostart" in sys.argv
    if smart_autostart:
        sys.argv.remove("--autostart")
    app = KeyVaultApp(start_hidden=start_hidden, smart_autostart=smart_autostart)
    sys.exit(app.run(sys.argv))


if __name__ == "__main__":
    main()
