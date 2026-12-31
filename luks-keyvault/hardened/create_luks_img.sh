#!/usr/bin/bash
set -euo pipefail
umask 077
export PATH="/usr/sbin:/usr/bin:/sbin:/bin"

# Hardened script tạo file ảnh LUKS2 (a.img) + đăng ký khóa FIDO2.
# - Chỉ hỏi Polkit (pkexec) 1 lần duy nhất; xác định user gốc từ PKEXEC_UID tin cậy.
# - Không dùng 'source' trên file cấu hình; parse an toàn với allowlist.
# - Bắt buộc IMAGE_PATH và MOUNT_POINT nằm trong chuỗi thư mục thuộc root (chống symlink/TOCTOU).
# - Pre-fill a.img bằng /dev/urandom, mặc định bật PIN FIDO2, gỡ đúng loop device của vault.

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[0;33m'
BLUE='\033[0;34m'
NC='\033[0m'

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SELF_SCRIPT="$SCRIPT_DIR/$(basename "${BASH_SOURCE[0]}")"

# Tự nâng quyền 1 lần duy nhất qua pkexec (không truyền biến môi trường không tin cậy)
if [[ "$EUID" -ne 0 ]]; then
    exec /usr/bin/pkexec /usr/bin/bash "$SELF_SCRIPT" "$@"
fi

if [[ -z "${PKEXEC_UID:-}" || ! "${PKEXEC_UID}" =~ ^[0-9]+$ || "${PKEXEC_UID}" -eq 0 ]]; then
    echo -e "${RED}Hãy chạy script bằng user thường (không chạy trực tiếp bằng root): ./create_luks_img.sh${NC}" >&2
    exit 1
fi

TARGET_USER="$(getent passwd "$PKEXEC_UID" | cut -d: -f1)"
if [[ -z "$TARGET_USER" || ! "$TARGET_USER" =~ ^[a-z_][a-z0-9_-]{0,31}$ || "$TARGET_USER" == "root" ]]; then
    echo -e "${RED}Không xác định được user hợp lệ từ PKEXEC_UID=$PKEXEC_UID.${NC}" >&2
    exit 1
fi

USER_UID="$(id -u "$TARGET_USER")"
USER_GID="$(id -g "$TARGET_USER")"

IMAGE_PATH="/var/lib/luks-keyvault/a.img"
MAPPER_NAME="kpxc_keyvault"
MOUNT_POINT="/mnt/luks-keyvault/$TARGET_USER"

validate_strict_path_syntax() {
    local p="$1"
    local label="$2"
    if [[ ! "$p" =~ ^/[a-zA-Z0-9_./-]+$ || "$p" == "/" || "$p" == */ ]]; then
        echo -e "${RED}$label không hợp lệ: $p${NC}" >&2
        exit 1
    fi
    if [[ "$p" == *"//"* || "$p" == *"/../"* || "$p" == *"/.." || "$p" == *"/./"* || "$p" == *"/." ]]; then
        echo -e "${RED}$label không được chứa '..' hoặc '.': $p${NC}" >&2
        exit 1
    fi
}

validate_root_owned_ancestors() {
    local p="$1"
    local label="$2"
    local check_target="${3:-yes}"
    validate_strict_path_syntax "$p" "$label"

    local IFS='/'
    read -ra parts <<< "${p#/}"
    local total="${#parts[@]}"
    local limit="$total"
    if [[ "$check_target" != "yes" ]]; then
        limit=$((total - 1))
    fi

    local cur=""
    local i
    for ((i = 0; i < limit; i++)); do
        cur="$cur/${parts[i]}"
        if [[ ! -e "$cur" && ! -L "$cur" ]]; then
            return 0
        fi
        if [[ -L "$cur" ]]; then
            echo -e "${RED}Từ chối symlink không an toàn trong $label: $cur${NC}" >&2
            exit 1
        fi
        local uid mode_oct
        uid="$(stat -c '%u' "$cur")"
        mode_oct="$(stat -c '%a' "$cur")"
        if [[ "$uid" -ne 0 ]]; then
            echo -e "${RED}$label phải nằm trong thư mục thuộc root ($cur thuộc uid=$uid).${NC}" >&2
            exit 1
        fi
        local mode_dec=$((8#$mode_oct))
        if (( (mode_dec & 0022) != 0 || (mode_dec & 01000) != 0 )); then
            echo -e "${RED}Thư mục không an toàn (group/other writable hoặc sticky) trong $label: $cur ($mode_oct)${NC}" >&2
            exit 1
        fi
    done
}

# Parse /etc/luks-keyvault.conf AN TOÀN (KHÔNG dùng 'source')
parse_config_safely() {
    local cfg="/etc/luks-keyvault.conf"
    [[ -e "$cfg" ]] || return 0
    validate_root_owned_ancestors "$cfg" "CONFIG_PATH" "yes"
    if [[ ! -f "$cfg" ]]; then
        echo -e "${RED}$cfg không phải regular file.${NC}" >&2
        exit 1
    fi

    local line k v
    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line#"${line%%[![:space:]]*}"}"
        line="${line%"${line##*[![:space:]]}"}"
        [[ -z "$line" || "$line" == \#* ]] && continue
        if [[ "$line" != *=* ]]; then
            echo -e "${RED}Dòng không hợp lệ trong $cfg${NC}" >&2
            exit 1
        fi
        k="${line%%=*}"
        v="${line#*=}"
        k="${k%"${k##*[![:space:]]}"}"
        v="${v#"${v%%[![:space:]]*}"}"
        case "$k" in
            USER)
                if [[ "$v" != "$TARGET_USER" ]]; then
                    echo -e "${RED}User hiện tại ($TARGET_USER) không khớp USER trong $cfg ($v).${NC}" >&2
                    exit 1
                fi
                ;;
            IMAGE_PATH) IMAGE_PATH="$v" ;;
            MAPPER_NAME) MAPPER_NAME="$v" ;;
            MOUNT_POINT) MOUNT_POINT="$v" ;;
            *)
                echo -e "${RED}Khóa không được phép trong $cfg: $k${NC}" >&2
                exit 1
                ;;
        esac
    done < "$cfg"
}

detach_image_loops() {
    local img="$1"
    local real_img loop_dev
    real_img="$(realpath -e "$img" 2>/dev/null || printf '%s' "$img")"
    while IFS= read -r loop_dev; do
        [[ "$loop_dev" =~ ^/dev/loop[0-9]+$ ]] && losetup -d "$loop_dev" 2>/dev/null || true
    done < <(losetup -j "$real_img" -O NAME --noheadings 2>/dev/null || true)
}

check_unencrypted_swap() {
    local dev rest unsafe=()
    if [[ -r /proc/swaps ]]; then
        while read -r dev rest; do
            [[ "$dev" == "Filename" || -z "$dev" ]] && continue
            if [[ "$dev" != /dev/dm-* && "$dev" != /dev/mapper/* && "$dev" != /dev/zram* ]]; then
                unsafe+=("$dev")
            fi
        done < /proc/swaps
    fi
    if [[ "${#unsafe[@]}" -gt 0 ]]; then
        echo -e "${YELLOW}[CẢNH BÁO] Phát hiện swap chưa mã hóa: ${unsafe[*]}${NC}"
        echo -e "${YELLOW}          Để chống rò rỉ mật khẩu/RAM xuống ổ cứng, nên dùng zram hoặc swap mã hóa LUKS.${NC}"
    fi
}

parse_config_safely

# Cho phép truyền đường dẫn và kích thước qua tham số
IMAGE_PATH="${1:-$IMAGE_PATH}"
SIZE_MB="${2:-32}"

if [[ ! "$MAPPER_NAME" =~ ^[a-zA-Z0-9_-]{1,48}$ ]]; then
    echo -e "${RED}MAPPER_NAME không hợp lệ: $MAPPER_NAME${NC}" >&2
    exit 1
fi
if [[ ! "$SIZE_MB" =~ ^[0-9]+$ ]] || (( SIZE_MB < 32 || SIZE_MB > 4096 )); then
    echo -e "${RED}Kích thước hợp lệ: số nguyên từ 32 đến 4096 MB (nhận: $SIZE_MB).${NC}" >&2
    exit 1
fi

validate_root_owned_ancestors "$IMAGE_PATH" "IMAGE_PATH" "no"
validate_root_owned_ancestors "$MOUNT_POINT" "MOUNT_POINT" "no"

echo -e "${BLUE}====================================================${NC}"
echo -e "${BLUE}  Tạo LUKS2 Vault (Hardened) + FIDO2 Enroll         ${NC}"
echo -e "${BLUE}====================================================${NC}"
echo "User        : $TARGET_USER"
echo "LUKS2 Image : $IMAGE_PATH (root:root 0600)"
echo "Size        : ${SIZE_MB} MB"
echo "Mapper      : $MAPPER_NAME"
echo "Mount point : $MOUNT_POINT"
echo
check_unencrypted_swap
echo

# 1. Tạo a.img (nếu chưa tồn tại)
if [[ -e "$IMAGE_PATH" || -L "$IMAGE_PATH" ]]; then
    validate_root_owned_ancestors "$IMAGE_PATH" "IMAGE_PATH" "yes"
    if [[ ! -f "$IMAGE_PATH" ]]; then
        echo -e "${RED}$IMAGE_PATH không phải regular file.${NC}" >&2
        exit 1
    fi
    echo -e "${YELLOW}File đã tồn tại: $IMAGE_PATH${NC}"
    read -r -p "Bỏ qua bước tạo mới và chuyển sang đăng ký FIDO2? (y/n): " skip_create
    if [[ "$skip_create" != "y" && "$skip_create" != "Y" ]]; then
        echo -e "${RED}Đã hủy. Nếu muốn tạo lại, hãy di chuyển hoặc xóa $IMAGE_PATH thủ công trước.${NC}"
        exit 0
    fi
else
    echo
    echo -e "${BLUE}--- [1/4] Tạo file ảnh $IMAGE_PATH (${SIZE_MB} MB, điền dữ liệu ngẫu nhiên CSPRNG) ---${NC}"
    img_dir="$(dirname "$IMAGE_PATH")"
    install -d -o root -g root -m 0700 "$img_dir"
    validate_root_owned_ancestors "$img_dir" "IMAGE_DIR" "yes"

    # Tạo nguyên tử (noclobber) rồi điền /dev/urandom để che giấu mẫu phân bổ khối trên ổ cứng
    ( set -C; : > "$IMAGE_PATH" )
    chown root:root "$IMAGE_PATH"
    chmod 0600 "$IMAGE_PATH"
    dd if=/dev/urandom of="$IMAGE_PATH" bs=1M count="$SIZE_MB" conv=notrunc,fsync status=progress

    echo
    echo -e "${BLUE}--- [2/4] Định dạng LUKS2 bảo mật tối đa (AES-XTS-512, SHA-512, 4K sector, Argon2id 1GiB/5s) ---${NC}"
    echo -e "${YELLOW}Nhập mật khẩu khôi phục mạnh (tối thiểu 12 ký tự, dùng khi mất khóa FIDO2):${NC}"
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
    cleanup_open() {
        sync || true
        umount "$MOUNT_POINT" 2>/dev/null || true
        if [[ -d "$MOUNT_POINT" && ! -L "$MOUNT_POINT" ]] && ! mountpoint -q "$MOUNT_POINT"; then
            chown root:root "$MOUNT_POINT" 2>/dev/null || true
            chmod 0000 "$MOUNT_POINT" 2>/dev/null || true
        fi
        if [[ -e "/dev/mapper/$MAPPER_NAME" ]]; then
            cryptsetup close "$MAPPER_NAME" 2>/dev/null || cryptsetup luksSuspend "$MAPPER_NAME" 2>/dev/null || true
        fi
        detach_image_loops "$IMAGE_PATH"
        echo 3 > /proc/sys/vm/drop_caches 2>/dev/null || true
    }
    trap cleanup_open EXIT

    cryptsetup open --type luks2 --disable-keyring "$IMAGE_PATH" "$MAPPER_NAME"
    mkfs.ext4 -F -q -L "KPXC_KEYVAULT" "/dev/mapper/$MAPPER_NAME"

    mp_parent="$(dirname "$MOUNT_POINT")"
    install -d -o root -g root -m 0711 "$mp_parent"
    validate_root_owned_ancestors "$mp_parent" "MOUNT_PARENT" "yes"
    install -d -o root -g root -m 0000 "$MOUNT_POINT"

    mount -o nodev,nosuid,noexec,noatime "/dev/mapper/$MAPPER_NAME" "$MOUNT_POINT"
    chown "$USER_UID:$USER_GID" "$MOUNT_POINT"
    chmod 0700 "$MOUNT_POINT"
    sync
    umount "$MOUNT_POINT"
    chown root:root "$MOUNT_POINT"
    chmod 0000 "$MOUNT_POINT"
    cryptsetup close "$MAPPER_NAME"
    detach_image_loops "$IMAGE_PATH"
    trap - EXIT
    echo -e "${GREEN}Hoàn tất tạo $IMAGE_PATH (ext4 trống, khóa chặt quyền root:root 0600)!${NC}"
fi

# 2. Đăng ký FIDO2 (mặc định BẬT PIN để bảo vệ khi mất cả máy và khóa)
echo
echo -e "${BLUE}--- [4/4] Liệt kê thiết bị FIDO2 hiện có ---${NC}"
systemd-cryptenroll --fido2-device=list || true
echo

read -r -p "Bạn có muốn đăng ký khóa FIDO2 vào $IMAGE_PATH ngay bây giờ? (Y/n): " do_fido2
do_fido2="${do_fido2:-Y}"
if [[ "$do_fido2" == "y" || "$do_fido2" == "Y" ]]; then
    read -r -p "Xóa slot FIDO2 cũ trước khi đăng ký mới? (y/N): " wipe_old
    if [[ "$wipe_old" == "y" || "$wipe_old" == "Y" ]]; then
        systemd-cryptenroll --wipe-slot=fido2 "$IMAGE_PATH" || true
    fi

    read -r -p "Nhập đường dẫn thiết bị FIDO2 (Enter để dùng 'auto', ví dụ /dev/hidraw0): " fido2_dev
    fido2_dev="${fido2_dev:-auto}"
    if [[ ! "$fido2_dev" =~ ^(auto|/dev/hidraw[0-9]{1,4})$ ]]; then
        echo -e "${RED}Thiết bị FIDO2 không hợp lệ: $fido2_dev (chỉ chấp nhận 'auto' hoặc '/dev/hidrawN').${NC}" >&2
        exit 1
    fi

    read -r -p "Yêu cầu mã PIN FIDO2? [Khuyến nghị mạnh] (Y/n): " fido2_pin
    fido2_pin="${fido2_pin:-Y}"
    if [[ "$fido2_pin" == "n" || "$fido2_pin" == "N" || "$fido2_pin" == "no" || "$fido2_pin" == "NO" ]]; then
        fido2_with_pin="no"
        echo -e "${YELLOW}[CẢNH BÁO] Tắt mã PIN FIDO2 sẽ giảm bảo mật: ai nhặt được khóa + máy đều có thể chạm để mở!${NC}"
    else
        fido2_with_pin="yes"
    fi

    read -r -p "Yêu cầu User Verification (chỉ bật nếu khóa có cảm biến sinh trắc như YubiKey Bio)? (y/N): " fido2_uv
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
        echo -e "${RED}Đăng ký FIDO2 thất bại.${NC}" >&2
        exit 1
    fi
fi

# Xóa page cache để không còn dấu vết trong RAM
sync
echo 3 > /proc/sys/vm/drop_caches || true

echo
echo -e "${GREEN}====================================================${NC}"
echo -e "${GREEN}  HOÀN TẤT!                                         ${NC}"
echo -e "${GREEN}====================================================${NC}"
echo "1. LUKS2 image : $IMAGE_PATH (root:root 0600)"
echo "2. Mount point : $MOUNT_POINT (mở khóa bằng GUI rồi dùng KeePassXC lưu keyfile vào đây)"
echo "3. Mở GUI      : /usr/local/bin/luks-keyvault"
