# LUKS KeyVault (GUI + FIDO2 + Chống Cold Boot cho KeePassXC)

Chương trình GUI (GTK4 + Libadwaita) cho RHEL 10 / KDE Plasma (Wayland) giúp bảo vệ **keyfile của KeePassXC** bên trong một file ảnh mã hóa **LUKS2 (`a.img`)**:

- **Mở khóa bằng FIDO2** (qua `libcryptsetup-token-systemd-fido2.so` có sẵn trên RHEL 10).
- **Chống Cold Boot khi `Win + L` hoặc đóng nắp / suspend**:
  - Giữ `systemd` sleep delay inhibit lock để hệ thống đợi đóng xong rồi mới ngủ.
  - Tự khóa **KeePassXC** (Secret Service D-Bus + `keepassxc --lock`).
  - `sync` → `umount` → `cryptsetup close` (xóa master key LUKS2 khỏi kernel RAM) → xóa page cache (`drop_caches`).
- **Tự hiện lại GUI khi mở khóa màn hình** (dùng KWin script trên KDE Wayland) với nút **Mở khóa bằng FIDO2**.
- Sau khi mở khóa FIDO2 thành công, có thể **tự mở lại KeePassXC**.

## Cấu trúc file

- `create_luks_img.sh` — Script all-in-one tạo `a.img` (LUKS2, Argon2id, 32 MB), tạo/nhập keyfile KeePassXC và đăng ký khóa FIDO2 (đồng bộ cờ `systemd-cryptenroll` với `Os_setup/Linux/Tools/unlock_luks.sh`, **không** đụng tới `dracut`/UKI).
- `luks_keyvault_helper.py` — Helper chạy với quyền root (qua `pkexec`), đọc cấu hình khóa cứng trong `/etc/luks-keyvault.conf`.
- `luks_keyvault_app.py` — Ứng dụng GUI GTK4/Libadwaita kiêm D-Bus daemon theo dõi khóa màn hình & đóng nắp.
- `install.sh` — Cài đặt helper, Polkit rule giới hạn quyền, desktop entry, autostart, KWin raise script và hỏi chạy `create_luks_img.sh` luôn trong một lần.
- `uninstall.sh` — Gỡ cài đặt (giữ nguyên file `a.img`).

## Cách cài đặt & tạo LUKS2 + FIDO2 (tất cả trong một)

```bash
cd /home/hoi/Prj/luks-keyvault
chmod +x install.sh uninstall.sh create_luks_img.sh luks_keyvault_app.py luks_keyvault_helper.py
./install.sh
```

Cuối `./install.sh`, chọn `y` để chạy luôn `create_luks_img.sh` (tạo `a.img`, tạo/nhập keyfile KeePassXC, liệt kê thiết bị FIDO2 bằng `systemd-cryptenroll --fido2-device=list`, và đăng ký với các cờ `--fido2-with-client-pin`, `--fido2-with-user-verification`, `--fido2-with-user-presence=yes`).

Hoặc chạy riêng bất cứ lúc nào:
```bash
./create_luks_img.sh
```

Mặc định:
- `a.img`: `/home/hoi/Prj/luks-keyvault/a.img`
- Mount point: `/home/hoi/Prj/luks-keyvault/mnt`
- Keyfile: `/home/hoi/Prj/luks-keyvault/mnt/keepassxc.key`

(Có thể đổi đường dẫn bằng tham số: `./install.sh /duong/dan/a.img /duong/dan/mnt`)

## Cách thiết lập lần đầu

1. Chạy `luks-keyvault` (hoặc tìm **LUKS KeyVault** trong menu ứng dụng).
2. Bấm **Tạo...** ở mục *Thiết lập ban đầu* để tạo `a.img` (LUKS2, 32 MB, Argon2id) và sinh keyfile ngẫu nhiên 64 byte (hoặc nhập keyfile cũ).
3. Cắm khóa FIDO2 (YubiKey...) rồi bấm **Đăng ký...** → chọn chế độ chỉ cần chạm khóa (nhanh nhất cho nút GUI) hoặc kèm mã PIN.
4. Nhấn nút sao chép cạnh **Keyfile cho KeePassXC**, sau đó mở KeePassXC → **Database → Database Settings → Security → Add additional protection → Add Key File** và chọn đường dẫn vừa sao chép.
5. Thử nhấn **`Win + L`** rồi mở khóa màn hình lại: cửa sổ **LUKS KeyVault** sẽ tự hiện lên với nút **Mở khóa bằng FIDO2**.

## Gỡ cài đặt

```bash
./uninstall.sh
```
