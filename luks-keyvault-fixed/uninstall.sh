#!/usr/bin/env bash
set -euo pipefail

TARGET_USER="$(id -un)"
if [[ "$TARGET_USER" == root ]]; then
  echo "Hãy chạy script bằng user thường." >&2
  exit 1
fi
USER_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
USER_UID="$(id -u "$TARGET_USER")"

echo "=== Gỡ cài đặt LUKS KeyVault ==="
echo "Ảnh LUKS được giữ nguyên tại /var/lib/luks-keyvault/$USER_UID/a.img."

systemctl --user disable --now luks-keyvault.service 2>/dev/null || true
systemctl --user disable --now luks-keyvault-logout.service 2>/dev/null || true
rm -f -- \
  "$USER_HOME/.config/systemd/user/luks-keyvault.service" \
  "$USER_HOME/.config/systemd/user/luks-keyvault-logout.service" \
  "$USER_HOME/.local/bin/luks-keyvault" \
  "$USER_HOME/.local/bin/luks-keyvault-raise.js" \
  "$USER_HOME/.local/share/applications/io.github.luks_keyvault.desktop" \
  "$USER_HOME/.config/autostart/luks-keyvault.desktop"
systemctl --user daemon-reload 2>/dev/null || true

if [[ -x /usr/local/libexec/luks-keyvault-helper ]]; then
  pkexec /usr/local/libexec/luks-keyvault-helper lock || true
fi
pkexec /usr/bin/rm -f -- \
  /usr/local/libexec/luks-keyvault-helper \
  /etc/polkit-1/rules.d/49-luks-keyvault.rules \
  /etc/luks-keyvault.conf

echo "Đã gỡ ứng dụng và quyền Polkit; ảnh LUKS vẫn được giữ nguyên."
