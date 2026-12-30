#!/usr/bin/env bash
# RHEL 10.3 + KDE Plasma 6 RAM Guard (Phương án A - v3)
#
# Tính năng trọn bộ:
#   1. Trả Meta+L và PowerDevil (LidAction=1) về mặc định KDE Plasma 6 -> 0% lỗi phím tắt, 0% lỗi Polkit.
#   2. Khi khóa màn hình (Windows+L, nút Lock, auto-lock) hoặc trước khi Sleep (gập nắp, menu Sleep):
#        - Đóng êm tiến trình chính Chrome/VS Code (SIGTERM chờ 5.0s -> SIGKILL nếu sót, xác nhận 0 PID).
#        - Khóa KeePassXC & xác nhận không còn Secret Service collection đang mở.
#   3. Khi mở khóa màn hình thành công (ActiveChanged(false)):
#        - Nếu KeePassXC đang khóa, tự động bật/hiện cửa sổ KeePassXC lên màn hình hiện tại
#          và ép ưu tiên lên trên cùng + focus bàn phím qua KWin 6 D-Bus Scripting (vượt Focus Stealing Prevention Wayland).
#   4. Chặn mở Chrome/VS Code khi KeePassXC đang khóa (keyring-safe-launch.py).
#   5. Gọi đồng thời ./install-system-hardening.sh (nằm ngay cùng thư mục) qua sudo để cài
#      InhibitDelayMaxSec=15, /usr/lib/systemd/system-sleep/99-ram-guard, và init_on_free=1.
#      (Truyền --user-only nếu chỉ muốn chạy lại phần user-space không cần sudo.)

set -Eeuo pipefail
umask 077

SKIP_SYSTEM=0
for arg in "$@"; do
    case "$arg" in
        --user-only) SKIP_SYSTEM=1 ;;
        *)
            echo "[ERROR] Tham số không hỗ trợ: $arg (chỉ hỗ trợ tùy chọn --user-only)" >&2
            exit 2
            ;;
    esac
done

if (( EUID == 0 )); then
    echo "[ERROR] Hãy chạy script này bằng user KDE bình thường (script sẽ tự gọi sudo cho phần hệ thống)." >&2
    exit 1
fi

case ":${XDG_CURRENT_DESKTOP:-}:" in
    *:KDE:*|*:Plasma:* ) ;;
    *)
        echo "[ERROR] Script này phải chạy bên trong phiên KDE Plasma." >&2
        echo "        Hiện tại XDG_CURRENT_DESKTOP='${XDG_CURRENT_DESKTOP:-unset}'" >&2
        exit 1
        ;;
esac

for cmd in bash python3 systemctl kwriteconfig6 kreadconfig6 readlink sed; do
    command -v "$cmd" >/dev/null 2>&1 || {
        echo "[ERROR] Thiếu lệnh bắt buộc: $cmd" >&2
        exit 1
    }
done

[[ -n "${DBUS_SESSION_BUS_ADDRESS:-}" ]] || {
    echo "[ERROR] Không tìm thấy DBUS_SESSION_BUS_ADDRESS. Hãy mở Konsole trong Plasma để chạy." >&2
    exit 1
}

python3 -c 'from gi.repository import Gio, GLib' >/dev/null 2>&1 || {
    echo "[ERROR] Thiếu PyGObject (gi.repository.Gio / GLib)." >&2
    exit 1
}

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
SYS_SCRIPT="$SCRIPT_DIR/install-system-hardening.sh"

USER_NAME=$(id -un)
USER_UID=$(id -u)
BIN_DIR="$HOME/.local/bin"
DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}"
APP_DIR="$DATA_DIR/applications"
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/kde-ram-guard"
UNIT_DIR="$HOME/.config/systemd/user"

mkdir -p "$BIN_DIR" "$APP_DIR" "$STATE_DIR" "$UNIT_DIR"

# ==============================================================================
# 1. DỌN SẠCH TÀN DƯ CŨ TRONG SYSTEMD, KGLOBALSHORTCUTSRC & POWERDEVILRC
# ==============================================================================
echo "[1/5] Dọn sạch service, shortcut hack cũ và tàn dư powerdevilrc..."

for old_svc in kde-ram-guard.service kde-ram-guard-prepare-sleep.service kde-ram-guard-daemon.service; do
    systemctl --user disable --now "$old_svc" >/dev/null 2>&1 || true
    rm -f "$UNIT_DIR/$old_svc"
done

rm -f \
    "$BIN_DIR/kde-sync-action.sh" \
    "$BIN_DIR/kde-sleep-watcher.py" \
    "$BIN_DIR/kde-prepare-sleep-watcher.py" \
    "$BIN_DIR/kde-inhibit-watcher.py" \
    "$BIN_DIR/keyring-safe-launch.sh" \
    "$STATE_DIR/kde-ram-guard-suspend.rules" \
    "$STATE_DIR/install-system-hardening.sh" \
    "$DATA_DIR/kglobalaccel/kde-sync-lock.desktop"

if command -v gdbus >/dev/null 2>&1; then
    for old_id in \
        "kde-sync-lock.desktop" \
        "net.local.kde-ram-guard-lock.desktop" \
        "net.local.kde-ram-guard-lock-v2.desktop" \
        "net.local.kde-ram-guard-lock-v3.desktop"; do
        gdbus call --session --dest org.kde.kglobalaccel --object-path /kglobalaccel \
            --method org.kde.KGlobalAccel.unregister "$old_id" "KDE RAM Guard Lock" \
            >/dev/null 2>&1 || true
        gdbus call --session --dest org.kde.kglobalaccel --object-path /kglobalaccel \
            --method org.kde.KGlobalAccel.unregister "$old_id" "KDE Sync Safe Lock" \
            >/dev/null 2>&1 || true
    done
fi

systemctl --user stop plasma-kglobalaccel.service >/dev/null 2>&1 || true
sleep 0.2

for old_id in \
    "kde-sync-lock.desktop" \
    "net.local.kde-ram-guard-lock.desktop" \
    "net.local.kde-ram-guard-lock-v2.desktop" \
    "net.local.kde-ram-guard-lock-v3.desktop"; do
    rm -f "$APP_DIR/$old_id"
    kwriteconfig6 --file kglobalshortcutsrc --group "$old_id" --key _launch --delete >/dev/null 2>&1 || true
    kwriteconfig6 --file kglobalshortcutsrc --group "$old_id" --key _k_friendly_name --delete >/dev/null 2>&1 || true
    kwriteconfig6 --file kglobalshortcutsrc --group services --group "$old_id" --key _launch --delete >/dev/null 2>&1 || true
    kwriteconfig6 --file kglobalshortcutsrc --group services --group "$old_id" --key _k_friendly_name --delete >/dev/null 2>&1 || true
done

python3 - <<'CLEAN_SHORTCUT_PY'
import os, re
path = os.path.expanduser("~/.config/kglobalshortcutsrc")
if os.path.isfile(path):
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        text = f.read()
    cleaned = re.sub(
        r"(?ms)^\[(?:services\]\[)?(?:kde-sync-lock|net\.local\.kde-ram-guard-lock(?:-v\d+)?)\.desktop\]\n.*?(?=^\[|\Z)",
        "",
        text,
    )
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip() + "\n"
    if cleaned != text:
        with open(path, "w", encoding="utf-8") as f:
            f.write(cleaned)
CLEAN_SHORTCUT_PY

kwriteconfig6 --file kglobalshortcutsrc --group ksmserver \
    --key "Lock Session" $'Screensaver\tMeta+L,Screensaver\tMeta+L,Lock Session'

for profile in AC Battery LowBattery; do
    kwriteconfig6 --file powerdevilrc --group "$profile" --group HandleButtonEvents --key lidAction --delete >/dev/null 2>&1 || true
    kwriteconfig6 --file powerdevilrc --group "$profile" --group RunScript --key scriptCommand --delete >/dev/null 2>&1 || true
    kwriteconfig6 --file powerdevilrc --group "$profile" --group RunScript --key scriptPhase --delete >/dev/null 2>&1 || true
    kwriteconfig6 --file powerdevilrc --group "$profile" --group SuspendAndShutdown --key LidAction 1
done
kwriteconfig6 --file kscreenlockerrc --group Daemon --key LockOnResume true

# ==============================================================================
# 2. CÀI KWIN 6 HELPER & DAEMON PYTHON THUẦN GIO.DBUS
# ==============================================================================
echo "[2/5] Cài KWin helper & daemon sự kiện D-Bus (~/.local/bin/kde-ram-guard-daemon.py)..."

KWIN_RAISE_JS="$BIN_DIR/kde-ram-guard-raise-keepassxc.js"
cat > "$KWIN_RAISE_JS" <<'KWIN_JS_EOF'
(function() {
    const wins = workspace.windowList();
    for (let i = 0; i < wins.length; i++) {
        const w = wins[i];
        const cls = (w.resourceClass || "").toLowerCase();
        const cap = (w.caption || "").toLowerCase();
        if (cls.indexOf("keepassxc") !== -1 || cap.indexOf("keepassxc") !== -1) {
            if (w.minimized) {
                w.minimized = false;
            }
            if (workspace.currentDesktop) {
                w.desktops = [workspace.currentDesktop];
            }
            w.demandsAttention = false;
            workspace.raiseWindow(w);
            workspace.activeWindow = w;
            return;
        }
    }
})();
KWIN_JS_EOF
chmod 600 "$KWIN_RAISE_JS"

DAEMON_PY="$BIN_DIR/kde-ram-guard-daemon.py"
cat > "$DAEMON_PY" <<'DAEMON_EOF'
#!/usr/bin/env python3
"""KDE Plasma 6 RAM Guard - Pure Gio.DBus Event-Driven Daemon (v3).

Handles:
  - Screen lock (ActiveChanged(true)): cleanly close Chrome/VS Code, lock KeePassXC.
  - Screen unlock (ActiveChanged(false)): if KeePassXC is locked, show KeePassXC window
    and force-raise + focus it via KWin 6 Scripting API so user can unlock immediately.
  - Pre-sleep (PrepareForSleep(true)): hold native logind sleep delay FD, close Chrome/VS Code,
    lock KeePassXC, then release FD so PowerDevil/logind suspends cleanly without Polkit.
"""

import os
import shutil
import signal
import subprocess
import threading
import time

from gi.repository import Gio, GLib

STATE_DIR = os.path.join(
    os.path.expanduser(os.environ.get("XDG_STATE_HOME", "~/.local/state")),
    "kde-ram-guard",
)
LOG_FILE = os.path.join(STATE_DIR, "guard.log")
KWIN_RAISE_JS = os.path.expanduser("~/.local/bin/kde-ram-guard-raise-keepassxc.js")
KWIN_SCRIPT_PLUGIN = "kde_ram_guard_raise_keepassxc"
MY_UID = os.getuid()

TARGET_COMMS = {
    "chrome",
    "chrome_crashpad",
    "chrome_crashpad_handler",
    "nacl_helper",
    "code",
    "code-insiders",
}
TARGET_EXE_PREFIXES = (
    "/opt/google/chrome/",
    "/usr/share/code/",
    "/usr/share/code-insiders/",
    "/usr/lib/code/",
    "/opt/vscode/",
)

_log_lock = threading.Lock()


def log(msg: str) -> None:
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n"
    with _log_lock:
        try:
            with open(LOG_FILE, "a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError:
            pass
    print(line, end="", flush=True)


def is_zombie_or_dead(pdir: str) -> bool:
    try:
        with open(f"{pdir}/stat", "r", encoding="utf-8", errors="ignore") as f:
            data = f.read()
        rparen = data.rfind(")")
        if rparen == -1:
            return False
        state = data[rparen + 2 : rparen + 3]
        return state in ("Z", "X", "x")
    except OSError:
        return True


def scan_target_processes():
    """Return (main_pids, all_pids) for live (non-zombie) Chrome & VS Code owned by MY_UID."""
    main_pids = []
    all_pids = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return main_pids, all_pids

    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        if pid == os.getpid():
            continue
        pdir = f"/proc/{pid}"
        try:
            st = os.stat(pdir)
            if st.st_uid != MY_UID or is_zombie_or_dead(pdir):
                continue
            with open(f"{pdir}/comm", "r", encoding="utf-8", errors="ignore") as f:
                comm = f.read().strip()
        except OSError:
            continue

        try:
            exe = os.readlink(f"{pdir}/exe")
        except OSError:
            exe = ""

        matched = (comm in TARGET_COMMS) or any(
            exe.startswith(prefix) for prefix in TARGET_EXE_PREFIXES
        )
        if not matched:
            continue

        all_pids.append(pid)

        if comm not in ("chrome_crashpad", "chrome_crashpad_handler", "nacl_helper"):
            try:
                with open(f"{pdir}/cmdline", "rb") as f:
                    args = f.read().split(b"\x00")
                if not any(a.startswith(b"--type=") for a in args):
                    main_pids.append(pid)
            except OSError:
                pass

    return main_pids, all_pids


def send_signal(pids, sig) -> None:
    for pid in pids:
        try:
            os.kill(pid, sig)
        except (ProcessLookupError, PermissionError):
            pass


def stop_chrome_and_vscode(reason: str) -> bool:
    main_pids, all_pids = scan_target_processes()
    if not all_pids:
        log(f"[{reason}] Chrome & VS Code đã tắt sẵn (0 PID).")
        return True

    term_targets = main_pids if main_pids else all_pids
    log(
        f"[{reason}] Gửi SIGTERM êm tới tiến trình chính Chrome/VS Code: {term_targets} "
        f"(tổng {len(all_pids)} PID)."
    )
    send_signal(term_targets, signal.SIGTERM)

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        _, remaining = scan_target_processes()
        if not remaining:
            log(f"[{reason}] Chrome & VS Code đã thoát êm hoàn toàn sau SIGTERM (0 PID).")
            return True
        time.sleep(0.05)

    _, remaining = scan_target_processes()
    if remaining:
        log(f"[{reason}] Quá 5.0s SIGTERM, gửi SIGKILL tới {len(remaining)} PID còn lại: {remaining}")
        send_signal(remaining, signal.SIGKILL)

    kill_deadline = time.monotonic() + 1.5
    while time.monotonic() < kill_deadline:
        _, remaining = scan_target_processes()
        if not remaining:
            log(f"[{reason}] Đã xác nhận 0 PID sống Chrome/VS Code sau SIGKILL.")
            return True
        send_signal(remaining, signal.SIGKILL)
        time.sleep(0.05)

    _, remaining = scan_target_processes()
    log(f"[{reason}] ERROR: Vẫn còn PID Chrome/VS Code sau SIGKILL: {remaining}")
    return False


def keepassxc_running() -> bool:
    try:
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            pdir = f"/proc/{name}"
            try:
                if os.stat(pdir).st_uid != MY_UID or is_zombie_or_dead(pdir):
                    continue
                with open(f"{pdir}/comm", "r", encoding="utf-8", errors="ignore") as f:
                    if f.read().strip() == "keepassxc":
                        return True
            except OSError:
                continue
    except OSError:
        pass
    return False


def get_keepassxc_cmd():
    if shutil.which("keepassxc"):
        return ["keepassxc"]
    if shutil.which("flatpak"):
        info = subprocess.run(
            ["flatpak", "info", "org.keepassxc.KeePassXC"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if info.returncode == 0:
            return ["flatpak", "run", "org.keepassxc.KeePassXC"]
    return None


def any_secret_collection_unlocked(session_bus: Gio.DBusConnection) -> bool:
    try:
        res = session_bus.call_sync(
            "org.freedesktop.secrets",
            "/org/freedesktop/secrets",
            "org.freedesktop.DBus.Properties",
            "Get",
            GLib.Variant("(ss)", ("org.freedesktop.Secret.Service", "Collections")),
            GLib.VariantType("(v)"),
            Gio.DBusCallFlags.NONE,
            1500,
            None,
        )
    except GLib.Error:
        return False

    collections = res.unpack()[0]
    if not collections:
        return False

    for path in collections:
        if not isinstance(path, str) or not path.startswith("/org/freedesktop/secrets/collection/"):
            continue
        try:
            prop = session_bus.call_sync(
                "org.freedesktop.secrets",
                path,
                "org.freedesktop.DBus.Properties",
                "Get",
                GLib.Variant("(ss)", ("org.freedesktop.Secret.Collection", "Locked")),
                GLib.VariantType("(v)"),
                Gio.DBusCallFlags.NONE,
                1000,
                None,
            )
            if prop.unpack()[0] is False:
                return True
        except GLib.Error:
            continue
    return False


def is_screen_locked(session_bus: Gio.DBusConnection) -> bool:
    try:
        res = session_bus.call_sync(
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
        return bool(res.unpack()[0])
    except GLib.Error:
        return False


def lock_keepassxc(session_bus: Gio.DBusConnection, reason: str) -> bool:
    unlocked = any_secret_collection_unlocked(session_bus)
    running = keepassxc_running()

    if not unlocked and not running:
        log(f"[{reason}] KeePassXC không chạy và không có Secret Service collection đang mở.")
        return True

    if running and not unlocked:
        log(f"[{reason}] Secret Service đã khóa; gửi dự phòng keepassxc --lock.")
    else:
        log(f"[{reason}] Secret Service đang mở; gửi lệnh khóa KeePassXC.")

    base_cmd = get_keepassxc_cmd()
    if base_cmd:
        try:
            subprocess.run(
                [*base_cmd, "--lock"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3.0,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            log(f"[{reason}] WARNING: Lệnh khóa KeePassXC quá thời gian 3s.")

    deadline = time.monotonic() + 2.5
    while time.monotonic() < deadline:
        if not any_secret_collection_unlocked(session_bus):
            log(f"[{reason}] Đã xác nhận tất cả Secret Service collections đã khóa.")
            return True
        time.sleep(0.05)

    log(f"[{reason}] ERROR: Vẫn còn Secret Service collection chưa khóa sau 2.5s!")
    return False


def raise_keepassxc_via_kwin(session_bus: Gio.DBusConnection) -> bool:
    """Use KWin 6 /Scripting D-Bus API to un-minimize, raise and focus KeePassXC on Wayland."""
    if not os.path.isfile(KWIN_RAISE_JS):
        return False
    try:
        # Unload stale instance if any
        try:
            session_bus.call_sync(
                "org.kde.KWin",
                "/Scripting",
                "org.kde.kwin.Scripting",
                "unloadScript",
                GLib.Variant("(s)", (KWIN_SCRIPT_PLUGIN,)),
                GLib.VariantType("(b)"),
                Gio.DBusCallFlags.NONE,
                1000,
                None,
            )
        except GLib.Error:
            pass

        res = session_bus.call_sync(
            "org.kde.KWin",
            "/Scripting",
            "org.kde.kwin.Scripting",
            "loadScript",
            GLib.Variant("(ss)", (KWIN_RAISE_JS, KWIN_SCRIPT_PLUGIN)),
            GLib.VariantType("(i)"),
            Gio.DBusCallFlags.NONE,
            1500,
            None,
        )
        script_id = int(res.unpack()[0])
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
                    GLib.Variant("(s)", (KWIN_SCRIPT_PLUGIN,)),
                    GLib.VariantType("(b)"),
                    Gio.DBusCallFlags.NONE,
                    1000,
                    None,
                )
            except GLib.Error:
                pass
        return True
    except GLib.Error as err:
        log(f"[unlock] WARNING: KWin Scripting raise KeePassXC lỗi: {err}")
        return False


class RamGuardDaemon:
    def __init__(self) -> None:
        self.session_bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.system_bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        self.loop = GLib.MainLoop()
        self._cleanup_lock = threading.Lock()
        self._unlock_lock = threading.Lock()
        self._fd_lock = threading.Lock()
        self._inhibit_fd = None
        self._last_lock_cleanup = 0.0
        self._last_unlock_raise = 0.0

    def acquire_inhibit_fd(self) -> None:
        with self._fd_lock:
            if self._inhibit_fd is not None:
                return
            try:
                reply, fd_list = self.system_bus.call_with_unix_fd_list_sync(
                    "org.freedesktop.login1",
                    "/org/freedesktop/login1",
                    "org.freedesktop.login1.Manager",
                    "Inhibit",
                    GLib.Variant(
                        "(ssss)",
                        (
                            "sleep",
                            "KDE RAM Guard",
                            "Close Chrome/VS Code and lock KeePassXC before suspend",
                            "delay",
                        ),
                    ),
                    GLib.VariantType("(h)"),
                    Gio.DBusCallFlags.NONE,
                    5000,
                    None,
                    None,
                )
                fd_idx = reply.unpack()[0]
                fds = fd_list.steal_fds() if fd_list is not None else []
                chosen = None
                for i, fd in enumerate(fds):
                    if i == fd_idx:
                        chosen = fd
                    else:
                        try:
                            os.close(fd)
                        except OSError:
                            pass
                if chosen is not None:
                    self._inhibit_fd = chosen
                    log(f"Đã giữ systemd sleep delay inhibitor FD={chosen}.")
                else:
                    log("ERROR: logind.Inhibit không trả về Unix FD hợp lệ.")
            except GLib.Error as err:
                log(f"ERROR: Không thể gọi logind.Inhibit: {err}")

    def release_inhibit_fd(self) -> None:
        with self._fd_lock:
            fd = self._inhibit_fd
            self._inhibit_fd = None
        if fd is not None:
            try:
                os.close(fd)
                log(f"Đã đóng delay inhibitor FD={fd}; nhả quyền cho PowerDevil/logind ngủ.")
            except OSError as err:
                log(f"WARNING: Lỗi đóng inhibitor FD={fd}: {err}")

    def run_cleanup(self, reason: str, dedupe_lock: bool = False) -> None:
        with self._cleanup_lock:
            now = time.monotonic()
            if dedupe_lock and (now - self._last_lock_cleanup) < 1.5:
                _, pids = scan_target_processes()
                if not pids and not any_secret_collection_unlocked(self.session_bus):
                    return
            started = time.monotonic()
            log(f"=== Bắt đầu dọn RAM ({reason}) ===")
            apps_ok = stop_chrome_and_vscode(reason)
            kp_ok = lock_keepassxc(self.session_bus, reason)
            elapsed = time.monotonic() - started
            status = "OK" if (apps_ok and kp_ok) else "WARNING"
            log(f"=== Kết thúc dọn RAM ({reason}): {status} trong {elapsed:.2f}s ===")
            if reason.startswith("screen-lock"):
                self._last_lock_cleanup = time.monotonic()

    def present_keepassxc_on_unlock(self) -> None:
        with self._unlock_lock:
            now = time.monotonic()
            if (now - self._last_unlock_raise) < 2.5:
                return
            self._last_unlock_raise = now

        # Đợi KScreenLocker đóng hẳn lớp khóa trên Wayland để KWin nhận focus chuẩn
        time.sleep(0.4)
        if is_screen_locked(self.session_bus):
            return

        if any_secret_collection_unlocked(self.session_bus):
            log("[unlock] KeePassXC đã mở khóa sẵn; không cần bật cửa sổ.")
            return

        base_cmd = get_keepassxc_cmd()
        if not base_cmd:
            log("[unlock] WARNING: Không tìm thấy lệnh keepassxc để mở lại.")
            return

        was_running = keepassxc_running()
        log(
            f"[unlock] Đưa cửa sổ KeePassXC lên ưu tiên để mở khóa "
            f"(đang chạy sẵn={was_running})."
        )
        try:
            subprocess.Popen(
                base_cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as err:
            log(f"[unlock] ERROR: Không thể gọi KeePassXC: {err}")
            return

        # Ép KWin đưa KeePassXC lên trên cùng & focus bàn phím (lặp lại ngắn nếu KeePassXC mới khởi chạy)
        delays = (0.3, 0.5) if was_running else (0.7, 0.8)
        for wait_sec in delays:
            time.sleep(wait_sec)
            if is_screen_locked(self.session_bus) or any_secret_collection_unlocked(self.session_bus):
                return
            raise_keepassxc_via_kwin(self.session_bus)

    def on_screensaver_active_changed(
        self, _conn, _sender, path, iface, _signal, params, _user_data
    ) -> None:
        active = bool(params.unpack()[0])
        if active:
            log(f"Nhận {iface}.ActiveChanged(true) tại {path} -> đóng Chrome/VS Code & khóa KeePassXC.")
            threading.Thread(
                target=self.run_cleanup,
                args=(f"screen-lock:{iface}", True),
                daemon=True,
            ).start()
        else:
            log(f"Nhận {iface}.ActiveChanged(false) tại {path} (đã mở khóa màn hình).")
            threading.Thread(
                target=self.present_keepassxc_on_unlock,
                daemon=True,
            ).start()

    def on_prepare_for_sleep(
        self, _conn, _sender, _path, _iface, _signal, params, _user_data
    ) -> None:
        going_to_sleep = bool(params.unpack()[0])
        if going_to_sleep:
            log("Nhận PrepareForSleep(true) -> chặn ngủ tạm thời để dọn sạch Chrome/VS Code & KeePassXC.")

            def _pre_sleep():
                try:
                    self.run_cleanup("pre-sleep", dedupe_lock=False)
                finally:
                    self.release_inhibit_fd()

            threading.Thread(target=_pre_sleep, daemon=True).start()
        else:
            log("Nhận PrepareForSleep(false) -> hệ thống đã thức dậy, đăng ký lại delay inhibitor.")
            threading.Thread(target=self.acquire_inhibit_fd, daemon=True).start()

    def start(self) -> None:
        for iface in ("org.freedesktop.ScreenSaver", "org.kde.screensaver"):
            self.session_bus.signal_subscribe(
                None,
                iface,
                "ActiveChanged",
                None,
                None,
                Gio.DBusSignalFlags.NONE,
                self.on_screensaver_active_changed,
                None,
            )

        self.system_bus.signal_subscribe(
            None,
            "org.freedesktop.login1.Manager",
            "PrepareForSleep",
            "/org/freedesktop/login1",
            None,
            Gio.DBusSignalFlags.NONE,
            self.on_prepare_for_sleep,
            None,
        )
        self.acquire_inhibit_fd()

        def _quit(*_args):
            log("Nhận tín hiệu dừng daemon; giải phóng inhibitor và thoát.")
            self.release_inhibit_fd()
            self.loop.quit()
            return GLib.SOURCE_REMOVE

        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, _quit)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, _quit)

        log("KDE RAM Guard D-Bus daemon v3 đã khởi động (ScreenSaver + Unlock KeePassXC + PrepareForSleep).")
        self.loop.run()


if __name__ == "__main__":
    RamGuardDaemon().start()
DAEMON_EOF
chmod 700 "$DAEMON_PY"

# ==============================================================================
# 3. CÀI FAIL-CLOSED LAUNCHER THUẦN PYTHON GIO.DBUS (CÓ TỰ ĐẨY KEEPASSXC LÊN ĐẦU)
# ==============================================================================
echo "[3/5] Cài fail-closed launcher cho Chrome & VS Code (~/.local/bin/keyring-safe-launch.py)..."

SAFE_LAUNCH_PY="$BIN_DIR/keyring-safe-launch.py"
cat > "$SAFE_LAUNCH_PY" <<'SAFE_EOF'
#!/usr/bin/env python3
"""Fail-closed launcher: only exec Chrome/VS Code after KeePassXC Secret Service is unlocked."""

import os
import shutil
import subprocess
import sys
import time

from gi.repository import Gio, GLib

KWIN_RAISE_JS = os.path.expanduser("~/.local/bin/kde-ram-guard-raise-keepassxc.js")
KWIN_SCRIPT_PLUGIN = "kde_ram_guard_raise_keepassxc"


def is_default_collection_unlocked(bus: Gio.DBusConnection) -> bool:
    try:
        res = bus.call_sync(
            "org.freedesktop.secrets",
            "/org/freedesktop/secrets",
            "org.freedesktop.Secret.Service",
            "ReadAlias",
            GLib.Variant("(s)", ("default",)),
            GLib.VariantType("(o)"),
            Gio.DBusCallFlags.NONE,
            1500,
            None,
        )
        path = res.unpack()[0]
    except GLib.Error:
        return False

    if not path or path == "/":
        return False

    try:
        prop = bus.call_sync(
            "org.freedesktop.secrets",
            path,
            "org.freedesktop.DBus.Properties",
            "Get",
            GLib.Variant("(ss)", ("org.freedesktop.Secret.Collection", "Locked")),
            GLib.VariantType("(v)"),
            Gio.DBusCallFlags.NONE,
            1500,
            None,
        )
        return prop.unpack()[0] is False
    except GLib.Error:
        return False


def raise_keepassxc_via_kwin(bus: Gio.DBusConnection) -> None:
    if not os.path.isfile(KWIN_RAISE_JS):
        return
    try:
        try:
            bus.call_sync(
                "org.kde.KWin",
                "/Scripting",
                "org.kde.kwin.Scripting",
                "unloadScript",
                GLib.Variant("(s)", (KWIN_SCRIPT_PLUGIN,)),
                GLib.VariantType("(b)"),
                Gio.DBusCallFlags.NONE,
                1000,
                None,
            )
        except GLib.Error:
            pass
        res = bus.call_sync(
            "org.kde.KWin",
            "/Scripting",
            "org.kde.kwin.Scripting",
            "loadScript",
            GLib.Variant("(ss)", (KWIN_RAISE_JS, KWIN_SCRIPT_PLUGIN)),
            GLib.VariantType("(i)"),
            Gio.DBusCallFlags.NONE,
            1500,
            None,
        )
        sid = int(res.unpack()[0])
        if sid >= 0:
            try:
                bus.call_sync(
                    "org.kde.KWin",
                    f"/Scripting/Script{sid}",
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
                    bus.call_sync(
                        "org.kde.KWin",
                        "/Scripting",
                        "org.kde.kwin.Scripting",
                        "unloadScript",
                        GLib.Variant("(s)", (KWIN_SCRIPT_PLUGIN,)),
                        GLib.VariantType("(b)"),
                        Gio.DBusCallFlags.NONE,
                        1000,
                        None,
                    )
                except GLib.Error:
                    pass
    except GLib.Error:
        pass


def start_keepassxc(bus: Gio.DBusConnection) -> None:
    if shutil.which("keepassxc"):
        subprocess.Popen(
            ["keepassxc"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    elif shutil.which("flatpak"):
        info = subprocess.run(
            ["flatpak", "info", "org.keepassxc.KeePassXC"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if info.returncode == 0:
            subprocess.Popen(
                ["flatpak", "run", "org.keepassxc.KeePassXC"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
    time.sleep(0.35)
    raise_keepassxc_via_kwin(bus)


def notify_blocked() -> None:
    if shutil.which("notify-send"):
        subprocess.run(
            [
                "notify-send",
                "-u",
                "critical",
                "KDE RAM Guard",
                "KeePassXC chưa mở khóa; đã chặn khởi chạy Chrome/VS Code.",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )


def main() -> None:
    if len(sys.argv) < 2:
        sys.stderr.write("Usage: keyring-safe-launch.py <target-binary> [args...]\n")
        sys.exit(2)

    target = sys.argv[1]
    args = sys.argv[2:]

    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    if not is_default_collection_unlocked(bus):
        start_keepassxc(bus)
        deadline = time.monotonic() + 120.0
        while time.monotonic() < deadline:
            time.sleep(0.5)
            if is_default_collection_unlocked(bus):
                break
        if not is_default_collection_unlocked(bus):
            notify_blocked()
            sys.exit(1)

    os.execv(target, [target, *args])


if __name__ == "__main__":
    main()
SAFE_EOF
chmod 700 "$SAFE_LAUNCH_PY"

CHROME_WRAPPER="$BIN_DIR/chrome-wrapper.sh"
for bin_path in /usr/bin/google-chrome-stable /usr/bin/google-chrome /opt/google/chrome/chrome; do
    if [[ -x "$bin_path" ]]; then
        REAL_CHROME=$(readlink -f "$bin_path")
        cat > "$CHROME_WRAPPER" <<WRAP_EOF
#!/usr/bin/env bash
exec /usr/bin/python3 "$SAFE_LAUNCH_PY" "$REAL_CHROME" "\$@"
WRAP_EOF
        chmod 700 "$CHROME_WRAPPER"
        break
    fi
done

for code_name in code code-insiders; do
    if [[ -x "/usr/bin/$code_name" ]]; then
        REAL_CODE=$(readlink -f "/usr/bin/$code_name")
        cat > "$BIN_DIR/${code_name}-wrapper.sh" <<WRAP_EOF
#!/usr/bin/env bash
exec /usr/bin/python3 "$SAFE_LAUNCH_PY" "$REAL_CODE" "\$@"
WRAP_EOF
        chmod 700 "$BIN_DIR/${code_name}-wrapper.sh"
    fi
done

shopt -s nullglob
for src in /usr/share/applications/*chrome*.desktop; do
    [[ -x "$CHROME_WRAPPER" ]] || continue
    dst="$APP_DIR/$(basename "$src")"
    cp -f "$src" "$dst"
    sed -i "s|^Exec=[^ ]*|Exec=$CHROME_WRAPPER|" "$dst"
done
for code_name in code code-insiders; do
    [[ -x "$BIN_DIR/${code_name}-wrapper.sh" ]] || continue
    for src in /usr/share/applications/*"$code_name"*.desktop; do
        dst="$APP_DIR/$(basename "$src")"
        cp -f "$src" "$dst"
        sed -i "s|^Exec=[^ ]*|Exec=$BIN_DIR/${code_name}-wrapper.sh|" "$dst"
    done
done
shopt -u nullglob

# ==============================================================================
# 4. NẠP LẠI CẤU HÌNH KDE & BẬT SYSTEMD USER SERVICE
# ==============================================================================
echo "[4/5] Nạp lại phím tắt mặc định KDE, PowerDevil và bật daemon v3..."

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$APP_DIR" >/dev/null 2>&1 || true
fi
if command -v kbuildsycoca6 >/dev/null 2>&1; then
    kbuildsycoca6 --noincremental >/dev/null 2>&1 || true
fi

systemctl --user start plasma-kglobalaccel.service >/dev/null 2>&1 || true
systemctl --user restart plasma-powerdevil.service

cat > "$UNIT_DIR/kde-ram-guard-daemon.service" <<UNIT_EOF
[Unit]
Description=KDE Plasma 6 RAM Guard (Event-Driven D-Bus Daemon)
PartOf=graphical-session.target
After=plasma-core.target plasma-powerdevil.service

[Service]
Type=simple
ExecStart=/usr/bin/python3 -u $DAEMON_PY
Restart=on-failure
RestartSec=2

[Install]
WantedBy=plasma-workspace.target
UNIT_EOF

systemctl --user daemon-reload
systemctl --user enable kde-ram-guard-daemon.service
systemctl --user restart kde-ram-guard-daemon.service

sleep 0.5
if ! systemctl --user is-active --quiet kde-ram-guard-daemon.service; then
    echo "[ERROR] kde-ram-guard-daemon.service không ở trạng thái active!" >&2
    systemctl --user status kde-ram-guard-daemon.service --no-pager >&2 || true
    exit 1
fi
echo "[OK] kde-ram-guard-daemon.service (v3) đang chạy bình thường."

# ==============================================================================
# 5. CHẠY ĐỒNG THỜI PHẦN HARDENING HỆ THỐNG BẰNG POLKIT (pkexec)
# ==============================================================================
if (( SKIP_SYSTEM )); then
    echo "[5/5] Bỏ qua phần hệ thống do có cờ --user-only."
else
    if [[ ! -f "$SYS_SCRIPT" ]]; then
        echo "[ERROR] Không tìm thấy $SYS_SCRIPT nằm cùng thư mục." >&2
        exit 1
    fi
    if command -v pkexec >/dev/null 2>&1; then
        echo "[5/5] Nâng quyền bằng Polkit (pkexec) để chạy $SYS_SCRIPT (nhập mật khẩu tài khoản admin/wheel)..."
        pkexec /usr/bin/bash "$SYS_SCRIPT" "$USER_UID" "$USER_NAME"
    else
        echo "[5/5] Không tìm thấy pkexec; chuyển sang sudo để chạy $SYS_SCRIPT..."
        sudo /usr/bin/bash "$SYS_SCRIPT" "$USER_UID" "$USER_NAME"
    fi
fi

cat <<DONE_EOF

================================================================================
[OK] HOÀN TẤT CÀI ĐẶT TRỌN BỘ KDE PLASMA 6 RAM GUARD (V3)
================================================================================
- Khóa màn hình (Windows+L / Lock) & Gập nắp Sleep:
    Tắt êm Chrome/VS Code -> Khóa KeePassXC -> (khi ngủ) chốt chặn cứng trước kernel.
- Mở khóa màn hình thành công:
    Nếu KeePassXC đang khóa -> tự bật/hiện cửa sổ KeePassXC lên trên cùng & focus
    bàn phím ngay lập tức để nhập mật khẩu mở khóa lại.
- Xem log trực tiếp:
    tail -f "$STATE_DIR/guard.log"
================================================================================
DONE_EOF
