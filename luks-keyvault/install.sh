#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_USER="${SUDO_USER:-$USER}"

if [[ "$TARGET_USER" == "root" ]]; then
  echo "Hãy chạy script bằng user thường (không dùng trực tiếp root): ./install.sh"
  exit 1
fi

USER_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
DEFAULT_IMAGE="$SCRIPT_DIR/a.img"
DEFAULT_MOUNT="$SCRIPT_DIR/mnt"
DEFAULT_MAPPER="kpxc_keyvault"

IMAGE_PATH="${1:-$DEFAULT_IMAGE}"
MOUNT_POINT="${2:-$DEFAULT_MOUNT}"

echo "=== Cài đặt LUKS KeyVault ==="
echo "User        : $TARGET_USER"
echo "LUKS2 Image : $IMAGE_PATH"
echo "Mapper      : $DEFAULT_MAPPER"
echo "Mount point : $MOUNT_POINT"
echo

# 1. Cài đặt privileged helper, config và Polkit rule (hỏi Polkit 1 lần duy nhất)
TMP_INSTALL="$(mktemp)"
trap 'rm -f "$TMP_INSTALL"' EXIT
cat > "$TMP_INSTALL" <<INSTEOF
#!/usr/bin/env bash
set -euo pipefail
install -d -m 0755 /usr/local/libexec
install -m 0755 "$SCRIPT_DIR/luks_keyvault_helper.py" /usr/local/libexec/luks-keyvault-helper

cat > /etc/luks-keyvault.conf <<EOF
USER=$TARGET_USER
IMAGE_PATH=$IMAGE_PATH
MAPPER_NAME=$DEFAULT_MAPPER
MOUNT_POINT=$MOUNT_POINT
EOF
chmod 0644 /etc/luks-keyvault.conf
chown root:root /etc/luks-keyvault.conf

# Polkit rule chỉ cho phép status / lock / unlock fido2 không cần hỏi lại mật khẩu
# (Bắt buộc để đóng hẳn LUKS2 tự động khi đóng nắp hoặc Win+L!)
cat > /etc/polkit-1/rules.d/49-luks-keyvault.rules <<EOF
polkit.addRule(function(action, subject) {
    if (action.id === "org.freedesktop.policykit.exec" &&
        action.lookup("program") === "/usr/local/libexec/luks-keyvault-helper" &&
        subject.user === "$TARGET_USER") {
        var cmd = action.lookup("command_line");
        if (cmd === "/usr/local/libexec/luks-keyvault-helper status" ||
            cmd === "/usr/local/libexec/luks-keyvault-helper lock" ||
            cmd === "/usr/local/libexec/luks-keyvault-helper lock --force-lazy" ||
            cmd === "/usr/local/libexec/luks-keyvault-helper unlock --method fido2") {
            return polkit.Result.YES;
        }
    }
});
EOF
chmod 0644 /etc/polkit-1/rules.d/49-luks-keyvault.rules
chown root:root /etc/polkit-1/rules.d/49-luks-keyvault.rules
INSTEOF
chmod 0755 "$TMP_INSTALL"
pkexec bash "$TMP_INSTALL"

# 3. Cài đặt GUI app vào ~/.local/bin
mkdir -p "$USER_HOME/.local/bin" "$USER_HOME/.local/share/applications" "$USER_HOME/.config/autostart"
install -m 0755 "$SCRIPT_DIR/luks_keyvault_app.py" "$USER_HOME/.local/bin/luks-keyvault"

# 4. Cài đặt KWin script để tự nâng cửa sổ GUI trên KDE Wayland khi mở khóa màn hình
cat > "$USER_HOME/.local/bin/luks-keyvault-raise.js" <<'EOF'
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
EOF

# 5. Desktop entry (Menu ứng dụng)
cat > "$USER_HOME/.local/share/applications/io.github.luks_keyvault.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=LUKS KeyVault
Comment=Quản lý a.img (LUKS2) chứa keyfile KeePassXC với FIDO2 và chống Cold Boot
Exec=$USER_HOME/.local/bin/luks-keyvault
Icon=changes-prevent-symbolic
Terminal=false
Categories=Utility;Security;
StartupWMClass=io.github.luks_keyvault
EOF

# 6. Autostart: tự hiện GUI nếu a.img đang khóa (vd sau shutdown), mở xong tự ẩn & chạy nền canh Meta+L / đóng nắp
cat > "$USER_HOME/.config/autostart/luks-keyvault.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=LUKS KeyVault Monitor
Comment=Mở khóa LUKS2 bằng FIDO2 & theo dõi khóa màn hình / đóng nắp để đóng hẳn LUKS2
Exec=$USER_HOME/.local/bin/luks-keyvault --autostart
Icon=changes-prevent-symbolic
Terminal=false
X-GNOME-Autostart-enabled=true
X-KDE-autostart-after=panel
EOF

# 7. Systemd user unit đảm bảo đóng hẳn LUKS2 khi LOGOUT (ổn định hơn bắt SIGTERM trong GUI)
mkdir -p "$USER_HOME/.config/systemd/user"
cat > "$USER_HOME/.config/systemd/user/luks-keyvault-logout.service" <<EOF
[Unit]
Description=Close LUKS KeyVault cleanly on graphical session logout
PartOf=graphical-session.target
After=graphical-session.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/true
ExecStop=/usr/bin/pkexec /usr/local/libexec/luks-keyvault-helper lock --force-lazy
TimeoutStopSec=15

[Install]
WantedBy=graphical-session.target
EOF

systemctl --user daemon-reload || true
systemctl --user enable --now luks-keyvault-logout.service || true

echo
echo "Cài đặt hoàn tất!"
echo "1. Mở ứng dụng: $USER_HOME/.local/bin/luks-keyvault (hoặc tìm 'LUKS KeyVault' trong menu)"
echo "2. Có thể tạo a.img + keyfile + đăng ký FIDO2 ngay bằng: $SCRIPT_DIR/create_luks_img.sh"
echo "3. Sao chép đường dẫn keyfile và thêm vào KeePassXC (Database Settings -> Security -> Add Key File)."
echo
read -r -p "Bạn có muốn chạy create_luks_img.sh ngay bây giờ để tạo a.img & đăng ký FIDO2 không? (y/n): " run_create
if [[ "$run_create" == "y" || "$run_create" == "Y" ]]; then
  bash "$SCRIPT_DIR/create_luks_img.sh" "$IMAGE_PATH"
fi

echo
echo "Đang mở GUI LUKS KeyVault..."
nohup "$USER_HOME/.local/bin/luks-keyvault" >/dev/null 2>&1 &
