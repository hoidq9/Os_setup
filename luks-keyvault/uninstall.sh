#!/usr/bin/env bash
set -euo pipefail

TARGET_USER="${SUDO_USER:-$USER}"
USER_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"

echo "=== Gỡ cài đặt LUKS KeyVault ==="
echo "(Không xóa file a.img hay keyfile của bạn!)"

systemctl --user disable --now luks-keyvault-logout.service 2>/dev/null || true
rm -f "$USER_HOME/.config/systemd/user/luks-keyvault-logout.service"
systemctl --user daemon-reload 2>/dev/null || true

rm -f "$USER_HOME/.local/bin/luks-keyvault"
rm -f "$USER_HOME/.local/bin/luks-keyvault-raise.js"
rm -f "$USER_HOME/.local/share/applications/io.github.luks_keyvault.desktop"
rm -f "$USER_HOME/.config/autostart/luks-keyvault.desktop"

pkexec bash -c 'rm -f /usr/local/libexec/luks-keyvault-helper /etc/polkit-1/rules.d/49-luks-keyvault.rules /etc/luks-keyvault.conf'

echo "Đã gỡ cài đặt xong. File a.img (nếu có) vẫn được giữ nguyên."
