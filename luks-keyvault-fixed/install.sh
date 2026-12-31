#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
TARGET_USER="$(id -un)"
if [[ "$TARGET_USER" == "root" ]]; then
  echo "Hãy chạy installer bằng user thường: ./install.sh" >&2
  exit 1
fi
if [[ $# -ne 0 ]]; then
  echo "Installer dùng vị trí ảnh và mount point được bảo vệ; không nhận đường dẫn tùy ý." >&2
  exit 2
fi

USER_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
USER_UID="$(id -u "$TARGET_USER")"
[[ -n "$USER_HOME" && "$USER_UID" =~ ^[0-9]+$ ]] || { echo "Không xác định được tài khoản hiện tại." >&2; exit 1; }

IMAGE_PATH="/var/lib/luks-keyvault/$USER_UID/a.img"
MOUNT_POINT="/run/luks-keyvault/$USER_UID/mnt"
MAPPER_NAME="kpxc_keyvault"

pkexec /bin/bash -c '
set -euo pipefail
SCRIPT_DIR=$1
TARGET_UID=${PKEXEC_UID:-}
[[ "$TARGET_UID" =~ ^[0-9]+$ ]] || { echo "Polkit did not provide a valid caller UID." >&2; exit 2; }
TARGET_USER="$(getent passwd "$TARGET_UID" | cut -d: -f1)"
[[ -n "$TARGET_USER" && "$TARGET_USER" != root ]] || exit 2
TARGET_USER_JSON="$(python3 -c "import json,sys; print(json.dumps(sys.argv[1]))" "$TARGET_USER")"
EXPECTED_IMAGE="/var/lib/luks-keyvault/$TARGET_UID/a.img"
if [[ -f /etc/luks-keyvault.conf ]]; then
    CURRENT_IMAGE="$(sed -n "s/^IMAGE_PATH=//p" /etc/luks-keyvault.conf | head -n 1)"
    if [[ -n "$CURRENT_IMAGE" && "$CURRENT_IMAGE" != "$EXPECTED_IMAGE" ]]; then
        echo "Existing vault config points to $CURRENT_IMAGE. Export/back up its keyfile before installing this fixed-path version." >&2
        exit 3
    fi
fi

install -d -o root -g root -m 0755 /usr/local/libexec
install -o root -g root -m 0755 "$SCRIPT_DIR/luks_keyvault_helper.py" /usr/local/libexec/luks-keyvault-helper
install -d -o root -g root -m 0700 /var/lib/luks-keyvault
install -d -o root -g root -m 0700 "/var/lib/luks-keyvault/$TARGET_UID"
install -d -o root -g root -m 0755 /run/luks-keyvault
umask 077
printf "USER=%s\nIMAGE_PATH=/var/lib/luks-keyvault/%s/a.img\nMAPPER_NAME=kpxc_keyvault\nMOUNT_POINT=/run/luks-keyvault/%s/mnt\n" \
    "$TARGET_USER" "$TARGET_UID" "$TARGET_UID" > /etc/luks-keyvault.conf
chown root:root /etc/luks-keyvault.conf
chmod 0644 /etc/luks-keyvault.conf
install -d -o root -g root -m 0755 /etc/polkit-1/rules.d

cat > /etc/polkit-1/rules.d/49-luks-keyvault.rules <<RULE_EOF
polkit.addRule(function(action, subject) {
    if (action.id === "org.freedesktop.policykit.exec" &&
        action.lookup("program") === "/usr/local/libexec/luks-keyvault-helper" &&
        subject.user === $TARGET_USER_JSON) {
        var cmd = action.lookup("command_line");
        if (cmd === "/usr/local/libexec/luks-keyvault-helper status" ||
            cmd === "/usr/local/libexec/luks-keyvault-helper lock" ||
            cmd === "/usr/local/libexec/luks-keyvault-helper unlock --method fido2") {
            return polkit.Result.YES;
        }
    }
});
RULE_EOF
chown root:root /etc/polkit-1/rules.d/49-luks-keyvault.rules
chmod 0644 /etc/polkit-1/rules.d/49-luks-keyvault.rules
' luks-keyvault-install "$SCRIPT_DIR"

mkdir -p "$USER_HOME/.local/bin" "$USER_HOME/.local/share/applications" "$USER_HOME/.config/systemd/user"
install -m 0755 "$SCRIPT_DIR/luks_keyvault_app.py" "$USER_HOME/.local/bin/luks-keyvault"

# Remove the older monitor unit/autostart entry before enabling the supervised unit.
systemctl --user disable --now luks-keyvault-logout.service 2>/dev/null || true
rm -f -- "$USER_HOME/.config/systemd/user/luks-keyvault-logout.service" "$USER_HOME/.config/autostart/luks-keyvault.desktop"

cat > "$USER_HOME/.local/bin/luks-keyvault-raise.js" <<'KWIN_EOF'
var clients = workspace.windowList ? workspace.windowList() : workspace.clientList();
for (var i = 0; i < clients.length; i++) {
    var c = clients[i];
    var cls = String(c.resourceClass || "").toLowerCase();
    var cap = String(c.caption || "").toLowerCase();
    if (cls.indexOf("luks_keyvault") !== -1 || cls.indexOf("luks-keyvault") !== -1 || cap.indexOf("luks keyvault") !== -1) {
        c.minimized = false;
        workspace.activeWindow = c;
        break;
    }
}
KWIN_EOF

cat > "$USER_HOME/.local/share/applications/io.github.luks_keyvault.desktop" <<DESKTOP_EOF
[Desktop Entry]
Type=Application
Name=LUKS KeyVault
Comment=Quản lý vault LUKS2 và keyfile KeePassXC với FIDO2
Exec="$USER_HOME/.local/bin/luks-keyvault"
Icon=changes-prevent-symbolic
Terminal=false
Categories=Utility;Security;
StartupWMClass=io.github.luks_keyvault
DESKTOP_EOF

cat > "$USER_HOME/.config/systemd/user/luks-keyvault.service" <<SERVICE_EOF
[Unit]
Description=LUKS KeyVault screen lock monitor
PartOf=graphical-session.target
After=graphical-session.target

[Service]
Type=simple
ExecStart=%h/.local/bin/luks-keyvault --autostart
ExecStopPost=%h/.local/bin/luks-keyvault --stop-hook
Restart=on-failure
RestartSec=2
TimeoutStopSec=30

[Install]
WantedBy=graphical-session.target
SERVICE_EOF

systemctl --user daemon-reload || true
systemctl --user enable --now luks-keyvault.service || true

echo "Đã cài LUKS KeyVault."
echo "Ảnh LUKS: $IMAGE_PATH (root-only; được helper quản lý)"
echo "Mount point: $MOUNT_POINT"
echo "Mở GUI: $USER_HOME/.local/bin/luks-keyvault"
read -r -p "Tạo vault và đăng ký FIDO2 ngay? (y/n): " run_create
if [[ "$run_create" == "y" || "$run_create" == "Y" ]]; then
  bash "$SCRIPT_DIR/create_luks_img.sh"
fi
