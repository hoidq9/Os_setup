#!/usr/bin/bash
set -euo pipefail
umask 077

# Hardened installer for LUKS KeyVault (RHEL 10 / KDE Plasma Wayland).
# - Installs privileged helper, GUI app, KWin raise script, desktop entry, Polkit rules,
#   and systemd sleep/shutdown failsafe units under root-owned paths.
# - Stores a.img in /var/lib/luks-keyvault (root:root 0700) and mounts on /mnt/luks-keyvault/<user>
#   (root:root 0000 when unmounted) to completely eliminate symlink/TOCTOU privilege escalation.
# - Uses single-quoted heredoc + positional arguments to eliminate shell/JS injection.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ "$EUID" -eq 0 ]]; then
    echo "Hãy chạy script bằng user thường (không dùng trực tiếp root/sudo): ./install.sh" >&2
    exit 1
fi

TARGET_USER="$(id -un)"
if [[ ! "$TARGET_USER" =~ ^[a-z_][a-z0-9_-]{0,31}$ || "$TARGET_USER" == "root" ]]; then
    echo "Tên user không hợp lệ: $TARGET_USER" >&2
    exit 1
fi

USER_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
DEFAULT_IMAGE="/var/lib/luks-keyvault/a.img"
DEFAULT_MOUNT="/mnt/luks-keyvault/$TARGET_USER"
DEFAULT_MAPPER="kpxc_keyvault"

IMAGE_PATH="${1:-$DEFAULT_IMAGE}"
MOUNT_POINT="${2:-$DEFAULT_MOUNT}"

validate_strict_path() {
    local p="$1"
    local label="$2"
    if [[ ! "$p" =~ ^/[a-zA-Z0-9_./-]+$ || "$p" == "/" || "$p" == */ ]]; then
        echo "Lỗi: $label không hợp lệ: $p" >&2
        exit 1
    fi
    if [[ "$p" == *"//"* || "$p" == *"/../"* || "$p" == *"/.." || "$p" == *"/./"* || "$p" == *"/." ]]; then
        echo "Lỗi: $label không được chứa '..' hoặc '.': $p" >&2
        exit 1
    fi
}

validate_strict_path "$IMAGE_PATH" "IMAGE_PATH"
validate_strict_path "$MOUNT_POINT" "MOUNT_POINT"

echo "=== Cài đặt LUKS KeyVault (Hardened) ==="
echo "User        : $TARGET_USER"
echo "LUKS2 Image : $IMAGE_PATH (root:root 0600)"
echo "Mapper      : $DEFAULT_MAPPER"
echo "Mount point : $MOUNT_POINT"
echo

# 1. Cài đặt toàn bộ thành phần hệ thống (root-owned) bằng 1 lần pkexec duy nhất
#    Dùng thư mục tạm 0700 + heredoc single-quote + tham số vị trí (0% rủi ro injection)
TMP_DIR="$(mktemp -d)"
chmod 0700 "$TMP_DIR"
trap 'rm -rf "$TMP_DIR"' EXIT
TMP_INSTALL="$TMP_DIR/install-root.sh"

cat > "$TMP_INSTALL" <<'INSTEOF'
#!/usr/bin/bash
set -euo pipefail
umask 077
export PATH="/usr/sbin:/usr/bin:/sbin:/bin"

SRC_DIR="$1"
CFG_USER="$2"
CFG_IMAGE="$3"
CFG_MAPPER="$4"
CFG_MOUNT="$5"

validate_path_arg() {
    local p="$1"
    local label="$2"
    if [[ ! "$p" =~ ^/[a-zA-Z0-9_./-]+$ || "$p" == "/" || "$p" == */ ]]; then
        echo "Lỗi: $label không hợp lệ: $p" >&2
        exit 1
    fi
    if [[ "$p" == *"//"* || "$p" == *"/../"* || "$p" == *"/.." || "$p" == *"/./"* || "$p" == *"/." ]]; then
        echo "Lỗi: $label không được chứa '..' hoặc '.': $p" >&2
        exit 1
    fi
}

validate_root_ancestors() {
    local p="$1"
    local label="$2"
    local IFS='/'
    read -ra parts <<< "${p#/}"
    local total="${#parts[@]}"
    local cur="" i
    for ((i = 0; i < total - 1; i++)); do
        cur="$cur/${parts[i]}"
        if [[ ! -e "$cur" && ! -L "$cur" ]]; then
            return 0
        fi
        if [[ -L "$cur" ]]; then
            echo "Lỗi: từ chối symlink trong $label: $cur" >&2
            exit 1
        fi
        local uid mode_oct mode_dec
        uid="$(stat -c '%u' "$cur")"
        mode_oct="$(stat -c '%a' "$cur")"
        mode_dec=$((8#$mode_oct))
        if [[ "$uid" -ne 0 ]] || (( (mode_dec & 0022) != 0 || (mode_dec & 01000) != 0 )); then
            echo "Lỗi: $label phải nằm hoàn toàn trong thư mục thuộc root không cho user ghi ($cur)." >&2
            echo "      Khuyến nghị dùng đường dẫn mặc định: /var/lib/luks-keyvault/a.img và /mnt/luks-keyvault/$CFG_USER" >&2
            exit 1
        fi
    done
}

if [[ ! "$CFG_USER" =~ ^[a-z_][a-z0-9_-]{0,31}$ || "$CFG_USER" == "root" ]]; then
    echo "Lỗi: USER không hợp lệ." >&2
    exit 1
fi
if [[ ! "$CFG_MAPPER" =~ ^[a-zA-Z0-9_-]{1,48}$ ]]; then
    echo "Lỗi: MAPPER_NAME không hợp lệ." >&2
    exit 1
fi
validate_path_arg "$CFG_IMAGE" "IMAGE_PATH"
validate_path_arg "$CFG_MOUNT" "MOUNT_POINT"
validate_root_ancestors "$CFG_IMAGE" "IMAGE_PATH"
validate_root_ancestors "$CFG_MOUNT" "MOUNT_POINT"

# Cài đặt helper, GUI app, KWin raise script và desktop entry thuộc root:root
install -d -o root -g root -m 0755 /usr/local/libexec /usr/local/bin /usr/local/share/luks-keyvault /usr/local/share/applications
install -o root -g root -m 0755 "$SRC_DIR/luks_keyvault_helper.py" /usr/local/libexec/luks-keyvault-helper
install -o root -g root -m 0755 "$SRC_DIR/luks_keyvault_app.py" /usr/local/bin/luks-keyvault

# KWin script đặt tại /usr/local/share (root-owned, user-space malware không sửa được)
cat > /usr/local/share/luks-keyvault/luks-keyvault-raise.js <<'KWINEOF'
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
KWINEOF
chown root:root /usr/local/share/luks-keyvault/luks-keyvault-raise.js
chmod 0644 /usr/local/share/luks-keyvault/luks-keyvault-raise.js

# Desktop entry hệ thống
cat > /usr/local/share/applications/io.github.luks_keyvault.desktop <<'DESKEOF'
[Desktop Entry]
Type=Application
Name=LUKS KeyVault
Comment=Quản lý a.img (LUKS2) chứa keyfile KeePassXC với FIDO2 và chống Cold Boot
Exec=/usr/local/bin/luks-keyvault
Icon=changes-prevent-symbolic
Terminal=false
Categories=Utility;Security;
StartupWMClass=io.github.luks_keyvault
DESKEOF
chown root:root /usr/local/share/applications/io.github.luks_keyvault.desktop
chmod 0644 /usr/local/share/applications/io.github.luks_keyvault.desktop

# Chuẩn bị thư mục lưu vault (root:root 0700) và mount point (root:root 0000 khi đóng)
install -d -o root -g root -m 0700 "$(dirname "$CFG_IMAGE")"
install -d -o root -g root -m 0711 "$(dirname "$CFG_MOUNT")"
if ! mountpoint -q "$CFG_MOUNT" 2>/dev/null; then
    install -d -o root -g root -m 0000 "$CFG_MOUNT"
fi

# Ghi /etc/luks-keyvault.conf với quyền 0600 root:root (ẩn khỏi user thường)
{
    printf 'USER=%s\n' "$CFG_USER"
    printf 'IMAGE_PATH=%s\n' "$CFG_IMAGE"
    printf 'MAPPER_NAME=%s\n' "$CFG_MAPPER"
    printf 'MOUNT_POINT=%s\n' "$CFG_MOUNT"
} > /etc/luks-keyvault.conf
chown root:root /etc/luks-keyvault.conf
chmod 0600 /etc/luks-keyvault.conf

# Polkit rule siết chặt:
# - status / lock / lock --force-kill: cho phép đúng CFG_USER (để tự khóa khi khóa màn hình/logout/suspend)
# - unlock --method fido2: CHỈ cho phép phiên cục bộ đang hoạt động (subject.local && subject.active)
# - init / enroll-fido2 / unlock --method passphrase: LUÔN hỏi xác thực quản trị viên Polkit
cat > /etc/polkit-1/rules.d/49-luks-keyvault.rules <<POLKITEOF
polkit.addRule(function(action, subject) {
    if (action.id === "org.freedesktop.policykit.exec" &&
        action.lookup("program") === "/usr/local/libexec/luks-keyvault-helper" &&
        subject.user === "${CFG_USER}") {
        var cmd = action.lookup("command_line");
        if (cmd === "/usr/local/libexec/luks-keyvault-helper status" ||
            cmd === "/usr/local/libexec/luks-keyvault-helper lock" ||
            cmd === "/usr/local/libexec/luks-keyvault-helper lock --force-kill") {
            return polkit.Result.YES;
        }
        if (cmd === "/usr/local/libexec/luks-keyvault-helper unlock --method fido2" &&
            subject.local && subject.active) {
            return polkit.Result.YES;
        }
    }
});
POLKITEOF
chown root:root /etc/polkit-1/rules.d/49-luks-keyvault.rules
chmod 0644 /etc/polkit-1/rules.d/49-luks-keyvault.rules

# Systemd root failsafe 1: Đảm bảo đóng LUKS2 TRƯỚC KHI suspend/hibernate ngay cả khi GUI đã crash
cat > /etc/systemd/system/luks-keyvault-lock-on-sleep.service <<'SLEEPEOF'
[Unit]
Description=LUKS KeyVault - Force-close LUKS2 before suspend or hibernate
Before=sleep.target suspend.target hibernate.target hybrid-sleep.target suspend-then-hibernate.target
StopWhenUnneeded=yes

[Service]
Type=oneshot
ExecStart=/usr/local/libexec/luks-keyvault-helper lock --force-kill
TimeoutStartSec=15

[Install]
WantedBy=sleep.target
SLEEPEOF
chown root:root /etc/systemd/system/luks-keyvault-lock-on-sleep.service
chmod 0644 /etc/systemd/system/luks-keyvault-lock-on-sleep.service

# Systemd root failsafe 2: Đảm bảo đóng LUKS2 trước khi shutdown/reboot
cat > /etc/systemd/system/luks-keyvault-lock-on-shutdown.service <<'DOWNEOF'
[Unit]
Description=LUKS KeyVault - Force-close LUKS2 before shutdown or reboot
After=local-fs.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/bin/true
ExecStop=/usr/local/libexec/luks-keyvault-helper lock --force-kill
TimeoutStopSec=15

[Install]
WantedBy=multi-user.target
DOWNEOF
chown root:root /etc/systemd/system/luks-keyvault-lock-on-shutdown.service
chmod 0644 /etc/systemd/system/luks-keyvault-lock-on-shutdown.service

systemctl daemon-reload
systemctl enable luks-keyvault-lock-on-sleep.service
systemctl enable --now luks-keyvault-lock-on-shutdown.service

if command -v restorecon >/dev/null 2>&1; then
    restorecon -RF \
        /usr/local/libexec/luks-keyvault-helper \
        /usr/local/bin/luks-keyvault \
        /usr/local/share/luks-keyvault \
        /usr/local/share/applications/io.github.luks_keyvault.desktop \
        /etc/luks-keyvault.conf \
        /etc/polkit-1/rules.d/49-luks-keyvault.rules \
        /etc/systemd/system/luks-keyvault-lock-on-sleep.service \
        /etc/systemd/system/luks-keyvault-lock-on-shutdown.service \
        "$(dirname "$CFG_IMAGE")" \
        "$(dirname "$CFG_MOUNT")" 2>/dev/null || true
fi
INSTEOF
chmod 0600 "$TMP_INSTALL"

/usr/bin/pkexec /usr/bin/bash "$TMP_INSTALL" \
    "$SCRIPT_DIR" "$TARGET_USER" "$IMAGE_PATH" "$DEFAULT_MAPPER" "$MOUNT_POINT"

# 2. Cài đặt dịch vụ systemd --user (tự restart nếu monitor crash + đóng hẳn LUKS2 khi logout)
mkdir -p "$USER_HOME/.config/systemd/user"

cat > "$USER_HOME/.config/systemd/user/luks-keyvault.service" <<'EOF'
[Unit]
Description=LUKS KeyVault GUI & D-Bus Lock Monitor
PartOf=graphical-session.target
After=graphical-session.target

[Service]
Type=simple
ExecStart=/usr/local/bin/luks-keyvault --autostart
Restart=on-failure
RestartSec=2

[Install]
WantedBy=graphical-session.target
EOF

cat > "$USER_HOME/.config/systemd/user/luks-keyvault-logout.service" <<'EOF'
[Unit]
Description=Close LUKS KeyVault cleanly on graphical session logout
PartOf=graphical-session.target
After=graphical-session.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/bin/true
ExecStop=/usr/bin/pkexec /usr/local/libexec/luks-keyvault-helper lock --force-kill
TimeoutStopSec=15

[Install]
WantedBy=graphical-session.target
EOF

if systemctl --user daemon-reload 2>/dev/null; then
    systemctl --user enable --now luks-keyvault-logout.service || true
    systemctl --user enable luks-keyvault.service || true
    # Gỡ file XDG autostart cũ nếu có để tránh khởi chạy trùng lặp
    rm -f "$USER_HOME/.config/autostart/luks-keyvault.desktop"
else
    # Fallback nếu môi trường không hỗ trợ systemd --user
    mkdir -p "$USER_HOME/.config/autostart"
    cat > "$USER_HOME/.config/autostart/luks-keyvault.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=LUKS KeyVault Monitor
Comment=Mở khóa LUKS2 bằng FIDO2 & theo dõi khóa màn hình / đóng nắp để đóng hẳn LUKS2
Exec=/usr/local/bin/luks-keyvault --autostart
Icon=changes-prevent-symbolic
Terminal=false
X-GNOME-Autostart-enabled=true
X-KDE-autostart-after=panel
EOF
fi

# Kiểm tra swap chưa mã hóa
if [[ -r /proc/swaps ]]; then
    unsafe_swaps=()
    while read -r dev _rest; do
        [[ "$dev" == "Filename" || -z "$dev" ]] && continue
        if [[ "$dev" != /dev/dm-* && "$dev" != /dev/mapper/* && "$dev" != /dev/zram* ]]; then
            unsafe_swaps+=("$dev")
        fi
    done < /proc/swaps
    if [[ "${#unsafe_swaps[@]}" -gt 0 ]]; then
        echo
        echo "[CẢNH BÁO BẢO MẬT] Phát hiện swap chưa mã hóa: ${unsafe_swaps[*]}"
        echo "  Nên tắt swap thường hoặc chuyển sang zram / swap mã hóa LUKS để tránh rò rỉ RAM xuống ổ cứng."
    fi
fi

echo
echo "Cài đặt hoàn tất!"
echo "1. Mở ứng dụng: /usr/local/bin/luks-keyvault (hoặc tìm 'LUKS KeyVault' trong menu)"
echo "2. File vault mặc định : $IMAGE_PATH (root:root 0600)"
echo "3. Thư mục mount       : $MOUNT_POINT (lưu keyfile KeePassXC vào đây sau khi mở khóa)"
echo
read -r -p "Bạn có muốn chạy create_luks_img.sh ngay bây giờ để tạo a.img & đăng ký FIDO2 không? (y/n): " run_create
if [[ "$run_create" == "y" || "$run_create" == "Y" ]]; then
    /usr/bin/bash "$SCRIPT_DIR/create_luks_img.sh" "$IMAGE_PATH"
fi

echo
echo "Đang khởi động dịch vụ / GUI LUKS KeyVault..."
if systemctl --user is-enabled luks-keyvault.service >/dev/null 2>&1; then
    systemctl --user restart luks-keyvault.service || true
else
    nohup /usr/local/bin/luks-keyvault >/dev/null 2>&1 &
fi
