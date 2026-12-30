#!/usr/bin/env bash
set -euo pipefail

# Tạo file ảnh LUKS2 (a.img), tạo/nhập keyfile KeePassXC và đăng ký khóa FIDO2
# Hỏi Polkit (pkexec) ĐÚNG 1 LẦN duy nhất — không dùng sudo.
# Đồng bộ cờ FIDO2 với Os_setup/Linux/Tools/unlock_luks.sh (không động tới dracut/UKI).

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[0;33m'
BLUE='\033[0;34m'
NC='\033[0m'

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SELF_SCRIPT="$SCRIPT_DIR/$(basename "${BASH_SOURCE[0]}")"

# Nếu chưa là root: tự nâng quyền 1 lần bằng Polkit (pkexec), truyền theo user gốc
if [[ "$EUID" -ne 0 ]]; then
    if [[ -z "${PKEXEC_UID:-}" ]]; then
        CALLER_USER="$USER"
    else
        CALLER_USER="$(id -un "$PKEXEC_UID")"
    fi
    exec pkexec env "ORIG_USER=$CALLER_USER" "ORIG_SCRIPT_DIR=$SCRIPT_DIR" bash "$SELF_SCRIPT" "$@"
fi

TARGET_USER="${ORIG_USER:-${PKEXEC_UID:+$(id -un "$PKEXEC_UID")}}"
if [[ -z "$TARGET_USER" || "$TARGET_USER" == "root" ]]; then
    echo -e "${RED}Hãy chạy script bằng user thường: ./create_luks_img.sh${NC}"
    exit 1
fi

SCRIPT_DIR="${ORIG_SCRIPT_DIR:-$SCRIPT_DIR}"
USER_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
USER_UID="$(id -u "$TARGET_USER")"
USER_GID="$(id -g "$TARGET_USER")"

# Đọc mặc định từ /etc/luks-keyvault.conf nếu đã cài đặt
IMAGE_PATH="$SCRIPT_DIR/a.img"
MAPPER_NAME="kpxc_keyvault"
MOUNT_POINT="$SCRIPT_DIR/mnt"

if [[ -f /etc/luks-keyvault.conf ]]; then
    # shellcheck disable=SC1091
    source /etc/luks-keyvault.conf
fi

# Cho phép truyền đường dẫn qua tham số
IMAGE_PATH="${1:-$IMAGE_PATH}"
SIZE_MB="${2:-32}"

echo -e "${BLUE}====================================================${NC}"
echo -e "${BLUE}  Tạo LUKS2 Vault (a.img) + FIDO2 Enroll            ${NC}"
echo -e "${BLUE}====================================================${NC}"
echo "User        : $TARGET_USER"
echo "LUKS2 Image : $IMAGE_PATH"
echo "Size        : ${SIZE_MB} MB"
echo "Mapper      : $MAPPER_NAME"
echo "Mount point : $MOUNT_POINT"
echo

# 1. Tạo a.img (nếu chưa tồn tại)
if [[ -f "$IMAGE_PATH" ]]; then
    echo -e "${YELLOW}File đã tồn tại: $IMAGE_PATH${NC}"
    read -r -p "Bỏ qua bước tạo mới và chuyển sang đăng ký FIDO2? (y/n): " skip_create
    if [[ "$skip_create" != "y" && "$skip_create" != "Y" ]]; then
        echo -e "${RED}Đã hủy. Nếu muốn tạo lại, hãy di chuyển hoặc xóa $IMAGE_PATH trước.${NC}"
        exit 0
    fi
else
    echo
    echo -e "${BLUE}--- [1/4] Tạo file ảnh $IMAGE_PATH (${SIZE_MB} MB) ---${NC}"
    mkdir -p "$(dirname "$IMAGE_PATH")"
    chown "$USER_UID:$USER_GID" "$(dirname "$IMAGE_PATH")"
    truncate -s "${SIZE_MB}M" "$IMAGE_PATH"
    chown "$USER_UID:$USER_GID" "$IMAGE_PATH"
    chmod 0600 "$IMAGE_PATH"

    echo
    echo -e "${BLUE}--- [2/4] Định dạng LUKS2 bảo mật tối đa (AES-XTS-512, SHA-512, 4K sector, Argon2id 1GiB/5s) ---${NC}"
    echo -e "${YELLOW}Nhập mật khẩu khôi phục (dùng khi mất khóa FIDO2):${NC}"
    cryptsetup luksFormat \
        --type luks2 \
        --cipher aes-xts-plain64 \
        --key-size 512 \
        --hash sha512 \
        --sector-size 4096 \
        --pbkdf argon2id \
        --iter-time 5000 \
        --pbkdf-memory 1048576 \
        --pbkdf-parallel 4 \
        "$IMAGE_PATH"

    echo
    echo -e "${BLUE}--- [3/4] Tạo filesystem ext4 trống (để KeePassXC tự tạo keyfile) ---${NC}"
    cryptsetup open --type luks2 --disable-keyring "$IMAGE_PATH" "$MAPPER_NAME"
    cleanup_open() {
        sync || true
        umount "$MOUNT_POINT" 2>/dev/null || true
        cryptsetup close "$MAPPER_NAME" 2>/dev/null || true
        losetup -D 2>/dev/null || true
    }
    trap cleanup_open EXIT

    mkfs.ext4 -F -q -L "KPXC_KEYVAULT" "/dev/mapper/$MAPPER_NAME"
    mkdir -p "$MOUNT_POINT"
    mount -o nodev,nosuid,noexec,noatime "/dev/mapper/$MAPPER_NAME" "$MOUNT_POINT"
    chown "$USER_UID:$USER_GID" "$MOUNT_POINT"
    chmod 0700 "$MOUNT_POINT"
    sync
    umount "$MOUNT_POINT"
    cryptsetup close "$MAPPER_NAME"
    trap - EXIT
    echo -e "${GREEN}Hoàn tất tạo $IMAGE_PATH (ext4 trống, quyền user)!${NC}"
fi

# 2. Đăng ký FIDO2 (giống logic Os_setup/Linux/Tools/unlock_luks.sh)
echo
echo -e "${BLUE}--- [4/4] Liệt kê thiết bị FIDO2 hiện có ---${NC}"
systemd-cryptenroll --fido2-device=list || true
echo

read -r -p "Bạn có muốn đăng ký khóa FIDO2 vào $IMAGE_PATH ngay bây giờ? (y/n): " do_fido2
if [[ "$do_fido2" == "y" || "$do_fido2" == "Y" ]]; then
    read -r -p "Xóa slot FIDO2 cũ trước khi đăng ký mới? (y/n, mặc định n): " wipe_old
    if [[ "$wipe_old" == "y" || "$wipe_old" == "Y" ]]; then
        systemd-cryptenroll --wipe-slot=fido2 "$IMAGE_PATH" || true
    fi

    read -r -p "Nhập đường dẫn thiết bị FIDO2 (Enter để dùng 'auto', ví dụ /dev/hidraw0): " fido2_dev
    fido2_dev="${fido2_dev:-auto}"

    read -r -p "Có yêu cầu mã PIN FIDO2 không? (y/n, mặc định n): " fido2_pin
    if [[ "$fido2_pin" == "y" || "$fido2_pin" == "Y" || "$fido2_pin" == "yes" || "$fido2_pin" == "YES" ]]; then
        fido2_with_pin="yes"
    else
        fido2_with_pin="no"
    fi

    read -r -p "Yêu cầu User Verification (UV - sinh trắc/PIN)? (y/n, mặc định n nếu không dùng PIN): " fido2_uv
    if [[ "$fido2_uv" == "y" || "$fido2_uv" == "Y" || "$fido2_uv" == "yes" || "$fido2_uv" == "YES" ]]; then
        fido2_with_uv="yes"
    else
        fido2_with_uv="no"
    fi

    echo
    echo -e "${YELLOW}Nhập mật khẩu khôi phục LUKS2, sau đó chạm vào khóa FIDO2 khi đèn nhấp nháy...${NC}"
    if systemd-cryptenroll \
        --fido2-device="$fido2_dev" \
        --fido2-with-client-pin="$fido2_with_pin" \
        --fido2-with-user-verification="$fido2_with_uv" \
        --fido2-with-user-presence=yes \
        "$IMAGE_PATH"; then
        echo -e "${GREEN}Đã đăng ký khóa FIDO2 thành công vào $IMAGE_PATH!${NC}"
    else
        echo -e "${RED}Đăng ký FIDO2 thất bại.${NC}"
        exit 1
    fi
fi

# Xóa page cache để không còn dấu vết dữ liệu vừa tạo trong RAM
sync
echo 3 > /proc/sys/vm/drop_caches || true

echo
echo -e "${GREEN}====================================================${NC}"
echo -e "${GREEN}  HOÀN TẤT!                                         ${NC}"
echo -e "${GREEN}====================================================${NC}"
echo "1. LUKS2 image : $IMAGE_PATH"
echo "2. Mount point : $MOUNT_POINT (mở khóa bằng GUI rồi dùng KeePassXC tự tạo keyfile vào đây)"
echo "3. Mở GUI      : luks-keyvault"
