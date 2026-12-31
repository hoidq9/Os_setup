#!/usr/bin/env bash
set -euo pipefail

HELPER="/usr/local/libexec/luks-keyvault-helper"
if [[ ! -x "$HELPER" ]]; then
  echo "Chưa cài helper. Hãy chạy ./install.sh trước." >&2
  exit 1
fi
if [[ $# -gt 1 ]]; then
  echo "Usage: $0 [size_mb]" >&2
  exit 2
fi
SIZE_MB="${1:-32}"
[[ "$SIZE_MB" =~ ^[0-9]+$ ]] && (( SIZE_MB >= 32 && SIZE_MB <= 4096 )) || {
  echo "Kích thước phải từ 32 đến 4096 MB." >&2
  exit 2
}

status_json="$(pkexec "$HELPER" status)"
IMAGE_PATH="$(printf '%s' "$status_json" | python3 -c 'import json,sys; print(json.load(sys.stdin)["image_path"])')"
MOUNT_POINT="$(printf '%s' "$status_json" | python3 -c 'import json,sys; print(json.load(sys.stdin)["mount_point"])')"
IMAGE_EXISTS="$(printf '%s' "$status_json" | python3 -c 'import json,sys; print("yes" if json.load(sys.stdin)["image_exists"] else "no")')"

if [[ "$IMAGE_EXISTS" == yes ]]; then
  echo "Vault đã tồn tại: $IMAGE_PATH"
  read -r -p "Bỏ qua tạo mới và đăng ký FIDO2? (y/n): " skip_create
  [[ "$skip_create" == "y" || "$skip_create" == "Y" ]] || exit 0
else
  read -r -s -p "Mật khẩu khôi phục LUKS2 (tối thiểu 12 byte): " recovery_pw
  echo
  read -r -s -p "Nhập lại mật khẩu: " recovery_pw_confirm
  echo
  if [[ "$recovery_pw" != "$recovery_pw_confirm" || ${#recovery_pw} -lt 12 ]]; then
    unset recovery_pw recovery_pw_confirm
    echo "Mật khẩu không khớp hoặc ngắn hơn 12 ký tự." >&2
    exit 1
  fi
  printf '%s\n' "$recovery_pw" | pkexec "$HELPER" init --size-mb "$SIZE_MB"
  unset recovery_pw recovery_pw_confirm
fi

echo
echo "Vault: $IMAGE_PATH"
echo "Mount point: $MOUNT_POINT"
echo "FIDO2 PIN và User Verification được bật mặc định."
read -r -p "Đăng ký khóa FIDO2 ngay? (y/n): " do_fido2
if [[ "$do_fido2" == "y" || "$do_fido2" == "Y" ]]; then
  read -r -p "Xóa slot FIDO2 cũ trước khi đăng ký? (y/n, mặc định n): " wipe_old
  if [[ "$wipe_old" == "y" || "$wipe_old" == "Y" ]]; then
    pkexec systemd-cryptenroll --wipe-slot=fido2 "$IMAGE_PATH"
  fi

  read -r -p "Thiết bị FIDO2 (Enter để dùng auto): " fido2_dev
  fido2_dev="${fido2_dev:-auto}"
  read -r -p "Yêu cầu PIN FIDO2? (Y/n): " pin_answer
  read -r -p "Yêu cầu User Verification? (Y/n): " uv_answer
  with_pin=yes
  with_uv=yes
  [[ "$pin_answer" == "n" || "$pin_answer" == "N" ]] && with_pin=no
  [[ "$uv_answer" == "n" || "$uv_answer" == "N" ]] && with_uv=no

  echo "Nhập mật khẩu khôi phục trong hộp thoại Polkit/terminal và chạm khóa khi được yêu cầu."
  pkexec systemd-cryptenroll \
    "--fido2-device=$fido2_dev" \
    "--fido2-with-client-pin=$with_pin" \
    "--fido2-with-user-verification=$with_uv" \
    --fido2-with-user-presence=yes \
    "$IMAGE_PATH"
  echo "Đã đăng ký FIDO2."
fi

echo
echo "Hoàn tất. Tạo keyfile KeePassXC trong $MOUNT_POINT khi vault đang mở."
