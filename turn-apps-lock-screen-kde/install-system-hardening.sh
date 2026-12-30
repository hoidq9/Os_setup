#!/usr/bin/env bash
# RHEL 10.3 System Hardening cho KDE Plasma 6 RAM Guard
# Chạy 1 lần với sudo (có thể chạy trực tiếp hoặc được gọi tự động bởi setup-rhel10-ram-guard.sh):
#   1. /etc/systemd/logind.conf.d/99-ram-guard.conf (InhibitDelayMaxSec=15)
#   2. /usr/lib/systemd/system-sleep/99-ram-guard (Python thuần, 0 fork, bỏ qua Zombie, an toàn SELinux)
#   3. Kernel arg init_on_free=1 qua grubby (ghi đè 0x00 lên trang RAM vật lý khi giải phóng)

set -Eeuo pipefail

if (( EUID != 0 )); then
    echo "[ERROR] Script này cần quyền root. Chạy: pkexec /usr/bin/bash $0 (hoặc sudo bash $0)" >&2
    exit 1
fi

TARGET_UID="${1:-${SUDO_UID:-${PKEXEC_UID:-}}}"
TARGET_USER="${2:-${SUDO_USER:-}}"

if [[ -z "$TARGET_USER" && -n "$TARGET_UID" && "$TARGET_UID" =~ ^[0-9]+$ && "$TARGET_UID" != "0" ]]; then
    TARGET_USER=$(id -un "$TARGET_UID" 2>/dev/null || true)
fi

if [[ -z "$TARGET_UID" || -z "$TARGET_USER" || "$TARGET_UID" == "0" ]]; then
    echo "[ERROR] Không xác định được user KDE cần bảo vệ." >&2
    echo "        Hãy truyền rõ: pkexec /usr/bin/bash $0 <UID> <USERNAME>" >&2
    exit 1
fi

if [[ ! "$TARGET_UID" =~ ^[0-9]+$ ]]; then
    echo "[ERROR] TARGET_UID không hợp lệ: '$TARGET_UID'" >&2
    exit 1
fi

echo "[SYSTEM 1/3] Cấu hình /etc/systemd/logind.conf.d/99-ram-guard.conf (InhibitDelayMaxSec=15)..."
mkdir -p /etc/systemd/logind.conf.d
cat > /etc/systemd/logind.conf.d/99-ram-guard.conf <<'LOGIND_EOF'
[Login]
InhibitDelayMaxSec=15
LOGIND_EOF
chmod 0644 /etc/systemd/logind.conf.d/99-ram-guard.conf

echo "[SYSTEM 2/3] Cài chốt chặn đồng bộ trước kernel (/usr/lib/systemd/system-sleep/99-ram-guard)..."
mkdir -p /usr/lib/systemd/system-sleep
cat > /usr/lib/systemd/system-sleep/99-ram-guard <<'SLEEP_EOF'
#!/usr/bin/env python3
"""Synchronous pre-sleep safety net (fast, zero-fork, zombie-safe, SELinux-safe)."""

import os
import signal
import subprocess
import sys
import time

if len(sys.argv) < 2 or sys.argv[1] != "pre":
    sys.exit(0)

TARGET_UID = __HOOK_TARGET_UID__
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


def log_journal(msg: str) -> None:
    try:
        subprocess.run(["logger", "-t", "kde-ram-guard", msg], check=False, timeout=1.0)
    except Exception:
        pass


def is_zombie(pdir: str) -> bool:
    try:
        with open(f"{pdir}/stat", "r", encoding="utf-8", errors="ignore") as f:
            data = f.read()
        rp = data.rfind(")")
        return rp != -1 and data[rp + 2 : rp + 3] in ("Z", "X", "x")
    except OSError:
        return True


def find_stragglers():
    main_pids = []
    all_pids = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return main_pids, all_pids

    for name in entries:
        if not name.isdigit():
            continue
        pdir = f"/proc/{name}"
        try:
            if os.stat(pdir).st_uid != TARGET_UID or is_zombie(pdir):
                continue
            with open(f"{pdir}/comm", "r", encoding="utf-8", errors="ignore") as f:
                comm = f.read().strip()
        except OSError:
            continue

        try:
            exe = os.readlink(f"{pdir}/exe")
        except OSError:
            exe = ""

        if comm in TARGET_COMMS or any(exe.startswith(p) for p in TARGET_EXE_PREFIXES):
            pid = int(name)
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


def try_kill(pids, sig) -> bool:
    """Return False if PermissionError (e.g. SELinux systemd_sleep_t) blocked killing."""
    denied = False
    for pid in pids:
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            pass
        except PermissionError:
            denied = True
    return not denied


started = time.monotonic()
main_pids, all_pids = find_stragglers()
if all_pids:
    log_journal(
        f"PRE-SLEEP FALLBACK: còn {len(all_pids)} PID Chrome/VS Code ({all_pids}) -> gửi SIGTERM trước."
    )
    if try_kill(main_pids or all_pids, signal.SIGTERM):
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            _, all_pids = find_stragglers()
            if not all_pids:
                break
            time.sleep(0.05)
        if all_pids:
            log_journal(f"PRE-SLEEP FALLBACK: còn {len(all_pids)} PID sau 2s -> SIGKILL.")
            if try_kill(all_pids, signal.SIGKILL):
                kill_deadline = time.monotonic() + 1.0
                while time.monotonic() < kill_deadline:
                    _, all_pids = find_stragglers()
                    if not all_pids:
                        break
                    time.sleep(0.05)
            else:
                log_journal(
                    "PRE-SLEEP WARNING: bị từ chối quyền SIGKILL (có thể do SELinux systemd_sleep_t)."
                )
    else:
        log_journal(
            "PRE-SLEEP WARNING: bị từ chối quyền SIGTERM (có thể do SELinux systemd_sleep_t)."
        )

# Chỉ drop page cache (1) để nhanh và không làm khựng desktop khi mở nắp
os.sync()
try:
    with open("/proc/sys/vm/drop_caches", "w", encoding="ascii") as f:
        f.write("1\n")
except OSError:
    pass

elapsed = time.monotonic() - started
_, remaining = find_stragglers()
log_journal(
    f"PRE-SLEEP DONE ({elapsed:.2f}s): UID={TARGET_UID}, còn lại {len(remaining)} PID Chrome/VS Code."
)
SLEEP_EOF
sed -i "s|__HOOK_TARGET_UID__|$TARGET_UID|g" /usr/lib/systemd/system-sleep/99-ram-guard
chmod 0755 /usr/lib/systemd/system-sleep/99-ram-guard
command -v restorecon >/dev/null 2>&1 && restorecon /usr/lib/systemd/system-sleep/99-ram-guard 2>/dev/null || true

echo "[SYSTEM 3/3] Kiểm tra & bật kernel arg init_on_free=1..."
NEED_REBOOT=0
if command -v grubby >/dev/null 2>&1; then
    if grep -qw 'init_on_free=1' /proc/cmdline; then
        echo "[OK] Kernel hiện tại đã bật sẵn init_on_free=1."
    else
        grubby --update-kernel=ALL --args="init_on_free=1"
        NEED_REBOOT=1
        echo "[OK] Đã thêm init_on_free=1 vào GRUB."
    fi
else
    echo "[WARNING] Không thấy grubby; hãy thêm thủ công 'init_on_free=1' vào GRUB."
fi

echo "[OK] Đã hoàn tất cài đặt lớp bảo vệ hệ thống cho user $TARGET_USER (UID=$TARGET_UID)."
if (( NEED_REBOOT )); then
    echo "     [LƯU Ý] Cần REBOOT 1 lần để áp dụng init_on_free=1 và InhibitDelayMaxSec=15."
fi
