# LUKS KeyVault (Phiên bản Hardened)

Phiên bản đã khắc phục toàn bộ các rủi ro bảo mật cho chương trình GUI (GTK4 + Libadwaita) quản lý **keyfile KeePassXC** bên trong container mã hóa **LUKS2 (`a.img`)** trên **RHEL 10 / KDE Plasma (Wayland)**.

## Các lỗ hổng đã được khắc phục

1. **Chống leo thang đặc quyền qua Symlink / TOCTOU (`Local Privilege Escalation`)**:
   - Đưa `a.img` vào `/var/lib/luks-keyvault/a.img` (`root:root`, `0600`) và thư mục mount vào `/mnt/luks-keyvault/<user>` (`root:root`, `0000` khi đang khóa; ext4 root thuộc `<user>:<group>` `0700` khi đang mở).
   - Helper và `create_luks_img.sh` kiểm tra **mọi thành phần thư mục cha** từ `/` đều không phải symlink, thuộc `root`, không cho group/other ghi và không có sticky bit.
   - Tạo file nguyên tử với `O_CREAT | O_EXCL | O_NOFOLLOW` / `set -C`, thao tác quyền qua file descriptor (`fchown`/`fchmod`).
   - Đưa cả GUI (`/usr/local/bin/luks-keyvault`), KWin raise script (`/usr/local/share/luks-keyvault/luks-keyvault-raise.js`) và desktop entry sang thư mục thuộc `root:root` để tiến trình user thường không thể chỉnh sửa/cài mã độc.
   - Kiểm tra `PKEXEC_UID` ngay bên trong helper, khóa cấu hình `/etc/luks-keyvault.conf` ở quyền `0600 root:root`, và chạy Python ở chế độ cô lập (`#!/usr/bin/python3 -I`) với `PATH` cố định.

2. **Xóa hoàn toàn Command Injection khi đăng ký FIDO2**:
   - Kiểm tra `device` chặt chẽ bằng regex `^(auto|/dev/hidraw[0-9]{1,4})$` ở cả GUI và helper.
   - Không nội suy chuỗi vào `bash -c`; sử dụng lệnh tĩnh với tham số vị trí được bọc ngoặc kép (`"$1"` .. `"$5"`) gọi trực tiếp `pkexec /usr/local/libexec/luks-keyvault-helper enroll-fido2` (chỉ hỏi xác thực Polkit **1 lần**).

3. **Loại bỏ `source` và heredoc không escape**:
   - `create_luks_img.sh` không còn `source /etc/luks-keyvault.conf` mà parse từng dòng với allowlist khóa cố định.
   - `install.sh` tạo thư mục tạm quyền `0700`, dùng heredoc single-quoted `<<'INSTEOF'` và truyền tham số vị trí.
   - `uninstall.sh` dùng script tĩnh single-quoted và đóng hẳn LUKS2 trước khi xóa helper.

4. **Mặc định bật mã PIN FIDO2 & hỗ trợ mở khóa FIDO2 + PIN trực tiếp từ GUI**:
   - Cả `create_luks_img.sh` và GUI đều mặc định `--fido2-with-client-pin=yes` + `--fido2-with-user-presence=yes`.
   - GUI tự động phát hiện token yêu cầu PIN (`fido2-clientPin-required`) để hiển thị hộp thoại nhập PIN và gửi qua PTY tắt `ECHO` (không lộ PIN qua argv/env/output).
   - Polkit rule yêu cầu thêm `subject.local && subject.active` cho `unlock --method fido2` (chặn phiên từ xa/SSH hoặc phiên nền kích hoạt mở khóa).

5. **Khắc phục lỗ hổng chống Cold Boot**:
   - Bổ sung dịch vụ **systemd cấp hệ thống (root)**: `luks-keyvault-lock-on-sleep.service` (`Before=sleep.target`) và `luks-keyvault-lock-on-shutdown.service` — đảm bảo LUKS2 **luôn đóng** trước khi ngủ/tắt máy ngay cả khi GUI đã crash hoặc bị kill.
   - Quản lý GUI monitor bằng `systemd --user` (`luks-keyvault.service`, `Restart=on-failure`) cùng `sleep:shutdown` delay inhibitor.
   - Chờ đồng bộ `keepassxc --lock` trước khi unmount.
   - Thay `umount -l` bằng đóng đích danh tiến trình của user đang giữ file trên mount point (`--force-kill`), kèm **failsafe `cryptsetup luksSuspend`** để chắc chắn xóa volume key khỏi kernel dm-crypt RAM ngay cả khi không thể unmount.
   - Tuần tự hóa các thao tác đặc quyền bằng `flock` (`/run/luks-keyvault.lock`), chỉ gỡ đúng loop device của `a.img` (không dùng `losetup -D` toàn cục).
   - Tắt core dump (`RLIMIT_CORE=0`) và chặn non-root `ptrace` (`PR_SET_DUMPABLE=0`), xóa sạch bộ đệm `bytearray` chứa PIN/mật khẩu trong bộ nhớ ngay sau khi dùng, điền `a.img` bằng `/dev/urandom` trước `luksFormat`, yêu cầu mật khẩu khôi phục tối thiểu 12 ký tự, và cảnh báo nếu hệ thống đang bật swap chưa mã hóa.

## Cấu trúc file

- `luks_keyvault_helper.py` — Helper đặc quyền (`root:root 0755`, chạy qua `pkexec` hoặc systemd sleep/shutdown).
- `luks_keyvault_app.py` — Ứng dụng GUI GTK4/Libadwaita & D-Bus monitor (`/usr/local/bin/luks-keyvault`).
- `create_luks_img.sh` — Script tạo `a.img` (LUKS2, AES-XTS-512, SHA-512, 4K sector, Argon2id 1GiB/5s, điền CSPRNG) và đăng ký FIDO2.
- `install.sh` — Cài đặt toàn bộ thành phần hệ thống, Polkit rule, dịch vụ systemd sleep/shutdown và user monitor.
- `uninstall.sh` — Đóng vault an toàn và gỡ cài đặt (giữ nguyên `/var/lib/luks-keyvault/a.img`).

## Cách cài đặt

```bash
cd hardened
chmod +x install.sh uninstall.sh create_luks_img.sh luks_keyvault_app.py luks_keyvault_helper.py
./install.sh
```

Đường dẫn mặc định:
- File ảnh LUKS2: `/var/lib/luks-keyvault/a.img` (`root:root`, `0600`)
- Thư mục mount: `/mnt/luks-keyvault/<user>` (`root:root 0000` khi khóa; `<user>:<group> 0700` khi mở)

> **Lưu ý:** Nếu truyền đường dẫn tùy chỉnh (`./install.sh /duong/dan/a.img /duong/dan/mnt`), toàn bộ thư mục cha phải thuộc `root` và không cho user thường ghi (để chống tấn công symlink/TOCTOU).

## Di chuyển `a.img` cũ sang bản Hardened

Nếu bạn đã có file `a.img` cũ nằm trong thư mục home:

```bash
sudo install -d -o root -g root -m 0700 /var/lib/luks-keyvault
sudo install -o root -g root -m 0600 /duong/dan/cu/a.img /var/lib/luks-keyvault/a.img
```

Sau đó kiểm tra lại trong GUI (`luks-keyvault`) hoặc đăng ký lại khóa FIDO2 có bật PIN nếu khóa cũ chưa yêu cầu PIN.

## Khuyến nghị bảo mật mức hệ điều hành (RHEL 10)

- **Swap & Hibernation:** Đảm bảo không dùng swap phân vùng/file chưa mã hóa (nên dùng `zram` mặc định của RHEL/Fedora hoặc swap nằm trên LUKS). GUI và script cài đặt sẽ cảnh báo tự động nếu phát hiện swap chưa mã hóa.
- **Lưu ý về bộ nhớ Python:** Dù đã bật `PR_SET_DUMPABLE=0`, `RLIMIT_CORE=0` và zeroize `bytearray` trong helper, chuỗi `str` do GTK trả về trong CPython không thể đảm bảo xóa tuyệt đối khỏi heap cho đến khi tiến trình thoát — do đó nên ưu tiên mở khóa bằng **FIDO2 + PIN** thay vì nhập mật khẩu khôi phục thường xuyên.
- **Flatpak KeePassXC:** Nếu cài KeePassXC qua Flatpak thay vì gói RPM, hãy dùng hộp thoại chọn file chuẩn (XDG Portal) hoặc cấp quyền đọc thư mục mount cụ thể:
  ```bash
  flatpak override --user --filesystem=/mnt/luks-keyvault/$USER org.keepassxc.KeePassXC
  ```

## Gỡ cài đặt

```bash
./uninstall.sh
```
