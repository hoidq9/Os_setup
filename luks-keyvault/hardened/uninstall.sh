#!/usr/bin/bash
set -euo pipefail
umask 077

if [[ "$EUID" -eq 0 ]]; then
    echo "Hãy chạy script bằng user thường (không chạy trực tiếp bằng root): ./uninstall.sh" >&2
    exit 1
fi

TARGET_USER="$(id -un)"
USER_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"

echo "=== Gỡ cài đặt LUKS KeyVault (Hardened) ==="
echo "(Không xóa file a.img hay keyfile bên trong vault của bạn!)"

# Dừng và gỡ các dịch vụ mức user
systemctl --user disable --now luks-keyvault.service 2>/dev/null || true
systemctl --user disable --now luks-keyvault-logout.service 2>/dev/null || true
rm -f "$USER_HOME/.config/systemd/user/luks-keyvault.service"
rm -f "$USER_HOME/.config/systemd/user/luks-keyvault-logout.service"
systemctl --user daemon-reload 2>/dev/null || true

# Dọn dẹp các file cũ mức user (nếu từng cài bản trước)
rm -f "$USER_HOME/.local/bin/luks-keyvault"
rm -f "$USER_HOME/.local/bin/luks-keyvault-raise.js"
rm -f "$USER_HOME/.local/share/applications/io.github.luks_keyvault.desktop"
rm -f "$USER_HOME/.config/autostart/luks-keyvault.desktop"

# Gỡ thành phần hệ thống (script tĩnh single-quoted, không nội suy biến)
/usr/bin/pkexec /usr/bin/bash -c '
set -euo pipefail
export PATH="/usr/sbin:/usr/bin:/sbin:/bin"

# Đóng hẳn LUKS2 trước khi xóa helper để không bỏ lại khóa trong RAM
if [[ -x /usr/local/libexec/luks-keyvault-helper && -f /etc/luks-keyvault.conf ]]; then
    /usr/local/libexec/luks-keyvault-helper lock --force-kill >/dev/null 2>&1 || true
fi

systemctl disable --now luks-keyvault-lock-on-sleep.service 2>/dev/null || true
systemctl disable --now luks-keyvault-lock-on-shutdown.service 2>/dev/null || true
rm -f \
    /etc/systemd/system/luks-keyvault-lock-on-sleep.service \
    /etc/systemd/system/luks-keyvault-lock-on-shutdown.service
systemctl daemon-reload 2>/dev/null || true

rm -f \
    /usr/local/libexec/luks-keyvault-helper \
    /usr/local/bin/luks-keyvault \
    /usr/local/share/luks-keyvault/luks-keyvault-raise.js \
    /usr/local/share/applications/io.github.luks_keyvault.desktop \
    /etc/polkit-1/rules.d/49-luks-keyvault.rules \
    /etc/luks-keyvault.conf \
    /run/luks-keyvault.lock

rmdir /usr/local/share/luks-keyvault 2>/dev/null || true
'

echo "Đã gỡ cài đặt xong. File vault (mặc định /var/lib/luks-keyvault/a.img) vẫn được giữ nguyên."
