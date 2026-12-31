# LUKS KeyVault

Ứng dụng GTK4/Libadwaita quản lý một vault LUKS2 dùng để lưu keyfile KeePassXC. Helper có quyền root chỉ chấp nhận ảnh và mount point tại các vị trí cố định, được bảo vệ bởi thư mục root-owned:

- Ảnh LUKS: `/var/lib/luks-keyvault/<UID>/a.img` (root-owned, mode `0600`).
- Mount point: `/run/luks-keyvault/<UID>/mnt` (parent root-owned, thư mục mount mode `0700`).
- Mapper: `kpxc_keyvault`.

Installer không nhận đường dẫn ảnh/mount tùy ý. Điều này giúp helper tránh chạy `chown`, `chmod`, mount hoặc cryptsetup trên đường dẫn user có thể thay bằng symlink.

Installer dừng nếu tìm thấy cấu hình cũ trỏ tới ảnh ở vị trí khác. Hãy dùng bản đang cài để mở vault cũ, sao lưu keyfile cần giữ, rồi gỡ bản cũ trước khi cài bản này. Ảnh cũ không được tự di chuyển hoặc xóa.

## Luồng hoạt động

1. `install.sh` cài helper root-owned, file cấu hình, rule Polkit và systemd user service.
2. `create_luks_img.sh` hoặc GUI yêu cầu mật khẩu khôi phục rồi gọi helper tạo LUKS2 và ext4.
3. Khi vault đang mở, tạo keyfile KeePassXC trực tiếp trong mount point. Ứng dụng không tự sinh keyfile.
4. Đăng ký FIDO2 với PIN và User Verification được bật mặc định. Có thể bỏ chọn trong GUI nếu thiết bị không hỗ trợ, nhưng việc đó làm giảm bảo vệ khi khóa bị mất.
5. Khi nhận sự kiện khóa màn hình, suspend hoặc shutdown, GUI yêu cầu KeePassXC khóa rồi đóng tiến trình KeePassXC trước khi helper unmount và đóng mapper. Sau khi mở vault lại, KeePassXC cần được mở lại và có thể yêu cầu mật khẩu database. Systemd user service khởi động lại GUI sau crash và chạy stop hook để thử khóa vault.

`drop_caches` không được dùng như cơ chế xóa bí mật khỏi RAM. Đóng mapper loại bỏ key khỏi mapping dm-crypt; ứng dụng cũng yêu cầu KeePassXC khóa hoặc đóng tiến trình nếu không gửi được yêu cầu khóa.

## Cài đặt

```bash
chmod +x install.sh uninstall.sh create_luks_img.sh
./install.sh
```

Installer sẽ hỏi Polkit để cài helper và rule. Chọn `y` ở câu hỏi cuối để tạo vault và đăng ký FIDO2 ngay, hoặc chạy sau:

```bash
./create_luks_img.sh
```

Để tạo vault từ GUI, mở **LUKS KeyVault** → **Tạo...**. Sau khi tạo, mount point sẽ hiện trong giao diện. Dùng KeePassXC để tạo/chọn keyfile và lưu file trong mount point đó.

Ảnh mã hóa nằm trong thư mục root-only để đường dẫn không thể bị thay bằng symlink; user thường không thể đọc/copy ảnh trực tiếp. Việc sao lưu ảnh cần quyền quản trị.

## Đăng ký FIDO2

Trong GUI chọn **Đăng ký...** hoặc chạy script tạo vault. Chế độ mặc định yêu cầu PIN, User Verification và chạm khóa. Nếu bỏ PIN/UV, người giữ khóa FIDO2 có thể mở vault bằng thao tác chạm khi có ảnh LUKS.

## Khóa tự động

Systemd user service giám sát tiến trình GUI và chạy stop hook sau khi GUI dừng. GUI theo dõi D-Bus screen saver và logind, đồng thời giữ sleep delay inhibit cho tới khi helper báo mapper đã đóng. Trạng thái monitor trong giao diện báo khi kết nối D-Bus thất bại. Nên kiểm tra hành vi khóa trên đúng desktop/session trước khi dựa vào tính năng này.

## Gỡ cài đặt

```bash
./uninstall.sh
```

Lệnh này gỡ ứng dụng và rule Polkit nhưng giữ ảnh LUKS tại `/var/lib/luks-keyvault/<UID>/a.img`. Hãy sao lưu ảnh và thông tin khôi phục trước khi gỡ nếu cần giữ dữ liệu lâu dài.
