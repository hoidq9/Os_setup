#!/usr/bin/env bash
# Gỡ sạch hoàn toàn KDE Plasma 6 RAM Guard và khôi phục mặc định KDE
set -Eeuo pipefail

if (( EUID == 0 )); then
    echo "[ERROR] Chạy script gỡ phần user bằng user thường (không sudo)." >&2
    exit 1
fi

BIN_DIR="$HOME/.local/bin"
DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}"
APP_DIR="$DATA_DIR/applications"
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/kde-ram-guard"
UNIT_DIR="$HOME/.config/systemd/user"

echo "[1/4] Dừng và gỡ toàn bộ systemd user services của RAM Guard..."
for svc in kde-ram-guard-daemon.service kde-ram-guard.service kde-ram-guard-prepare-sleep.service; do
    systemctl --user disable --now "$svc" >/dev/null 2>&1 || true
    rm -f "$UNIT_DIR/$svc"
done
systemctl --user daemon-reload

echo "[2/4] Xóa scripts, wrappers và .desktop override ở cấp user..."
rm -f \
    "$BIN_DIR/kde-ram-guard-daemon.py" \
    "$BIN_DIR/kde-ram-guard-raise-keepassxc.js" \
    "$BIN_DIR/keyring-safe-launch.py" \
    "$BIN_DIR/keyring-safe-launch.sh" \
    "$BIN_DIR/kde-sync-action.sh" \
    "$BIN_DIR/kde-sleep-watcher.py" \
    "$BIN_DIR/kde-prepare-sleep-watcher.py" \
    "$BIN_DIR/kde-inhibit-watcher.py" \
    "$BIN_DIR/chrome-wrapper.sh" \
    "$BIN_DIR/code-wrapper.sh" \
    "$BIN_DIR/code-insiders-wrapper.sh" \
    "$BIN_DIR/google-chrome-stable" \
    "$BIN_DIR/google-chrome" \
    "$BIN_DIR/code" \
    "$BIN_DIR/code-insiders" \
    "$STATE_DIR/install-system-hardening.sh" \
    "$DATA_DIR/kglobalaccel/kde-sync-lock.desktop"

shopt -s nullglob
for f in "$APP_DIR"/*chrome*.desktop "$APP_DIR"/*code*.desktop; do
    if grep -qE 'chrome-wrapper\.sh|code(-insiders)?-wrapper\.sh' "$f" 2>/dev/null; then
        rm -f "$f"
    fi
done
shopt -u nullglob

echo "[3/4] Khôi phục phím tắt Meta+L và PowerDevil về mặc định KDE Plasma 6..."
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

kwriteconfig6 --file kglobalshortcutsrc --group ksmserver \
    --key "Lock Session" $'Meta+L\tScreensaver,Meta+L\tScreensaver,Lock Session'

for profile in AC Battery LowBattery; do
    kwriteconfig6 --file powerdevilrc --group "$profile" --group HandleButtonEvents --key lidAction --delete >/dev/null 2>&1 || true
    kwriteconfig6 --file powerdevilrc --group "$profile" --group RunScript --key scriptCommand --delete >/dev/null 2>&1 || true
    kwriteconfig6 --file powerdevilrc --group "$profile" --group RunScript --key scriptPhase --delete >/dev/null 2>&1 || true
    kwriteconfig6 --file powerdevilrc --group "$profile" \
        --group SuspendAndShutdown --key LidAction 1
done
kwriteconfig6 --file kscreenlockerrc --group Daemon --key LockOnResume true

command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$APP_DIR" >/dev/null 2>&1 || true
command -v kbuildsycoca6 >/dev/null 2>&1 && kbuildsycoca6 --noincremental >/dev/null 2>&1 || true
systemctl --user start plasma-kglobalaccel.service >/dev/null 2>&1 || true
systemctl --user restart plasma-powerdevil.service >/dev/null 2>&1 || true

echo "[4/4] Hoàn tất gỡ phần User-space."
echo ""
echo "Nếu bạn đã từng chạy phần hệ thống bằng sudo, gỡ bằng lệnh:"
echo "  sudo rm -f /etc/systemd/logind.conf.d/99-ram-guard.conf /usr/lib/systemd/system-sleep/99-ram-guard"
echo "  # (Tùy chọn) bỏ init_on_free=1 nếu muốn: sudo grubby --update-kernel=ALL --remove-args=\"init_on_free=1\""
echo "  # Log cũ vẫn giữ tại: $STATE_DIR"
