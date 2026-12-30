#!/usr/bin/env python3
"""
Privileged helper for LUKS KeyVault.
Installed to /usr/local/libexec/luks-keyvault-helper (owned by root:root, mode 0755).
Invoked via pkexec. Reads target paths from /etc/luks-keyvault.conf when present
so Polkit passwordless rules (for lock/status/unlock) cannot be abused on arbitrary files.
"""

import argparse
import json
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

CONFIG_PATH = Path("/etc/luks-keyvault.conf")
SAFE_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,48}$")


def emit(payload: dict, exit_code: int = 0) -> None:
    print(json.dumps(payload, ensure_ascii=False))
    sys.exit(exit_code)


def run_cmd(cmd: list[str], input_bytes: bytes | None = None, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        input=input_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=check,
    )


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        emit({"ok": False, "error": f"Không tìm thấy cấu hình {CONFIG_PATH}. Hãy chạy install.sh trước."}, 1)
    cfg: dict[str, str] = {}
    for raw_line in CONFIG_PATH.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        cfg[k.strip()] = v.strip().strip('"').strip("'")

    required = ["USER", "IMAGE_PATH", "MAPPER_NAME", "MOUNT_POINT"]
    for key in required:
        if not cfg.get(key):
            emit({"ok": False, "error": f"Thiếu trường {key} trong {CONFIG_PATH}."}, 1)

    if not SAFE_NAME_RE.match(cfg["MAPPER_NAME"]):
        emit({"ok": False, "error": "MAPPER_NAME không hợp lệ."}, 1)

    # Validate user exists
    try:
        pw = pwd.getpwnam(cfg["USER"])
    except KeyError:
        emit({"ok": False, "error": f"User không tồn tại: {cfg['USER']}"}, 1)

    cfg["_UID"] = str(pw.pw_uid)
    cfg["_GID"] = str(pw.pw_gid)
    cfg["_HOME"] = pw.pw_dir
    return cfg


def ensure_root() -> None:
    if os.geteuid() != 0:
        emit({"ok": False, "error": "Helper này cần quyền root (chạy qua pkexec)."}, 1)


def is_mapper_open(mapper_name: str) -> bool:
    return Path(f"/dev/mapper/{mapper_name}").exists()


def is_mounted(mount_point: str) -> bool:
    mp = os.path.realpath(mount_point)
    try:
        with open("/proc/mounts", "r", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and os.path.realpath(parts[1]) == mp:
                    return True
    except OSError:
        return False
    return False


def has_fido2_token(image_path: str) -> bool:
    if not Path(image_path).is_file():
        return False
    proc = run_cmd(["cryptsetup", "luksDump", "--dump-json-metadata", image_path])
    if proc.returncode != 0:
        return False
    try:
        meta = json.loads(proc.stdout.decode("utf-8", errors="replace"))
        tokens = meta.get("tokens", {})
        return any(t.get("type") == "systemd-fido2" for t in tokens.values())
    except Exception:
        return False


def get_status(cfg: dict) -> dict:
    img = cfg["IMAGE_PATH"]
    mapper = cfg["MAPPER_NAME"]
    mp = cfg["MOUNT_POINT"]

    img_exists = Path(img).is_file()
    mapper_open = is_mapper_open(mapper)
    mounted = is_mounted(mp)
    fido2 = has_fido2_token(img) if img_exists else False

    return {
        "ok": True,
        "image_path": img,
        "mapper_name": mapper,
        "mount_point": mp,
        "image_exists": img_exists,
        "mapper_open": mapper_open,
        "mounted": mounted,
        "fido2_enrolled": fido2,
    }


def ensure_mount_dir(mount_point: str, uid: int, gid: int) -> None:
    p = Path(mount_point)
    p.mkdir(parents=True, exist_ok=True)
    os.chown(p, uid, gid)
    os.chmod(p, 0o700)


def mount_mapper(mapper_name: str, mount_point: str, uid: int, gid: int) -> tuple[bool, str]:
    ensure_mount_dir(mount_point, uid, gid)
    if is_mounted(mount_point):
        return True, ""
    dev = f"/dev/mapper/{mapper_name}"
    proc = run_cmd([
        "mount",
        "-o", "nodev,nosuid,noexec,noatime",
        dev,
        mount_point,
    ])
    if proc.returncode != 0:
        return False, proc.stderr.decode("utf-8", errors="replace").strip() or "Lỗi mount."
    return True, ""


def cmd_status(cfg: dict) -> None:
    emit(get_status(cfg))


def cmd_unlock(cfg: dict, method: str) -> None:
    img = cfg["IMAGE_PATH"]
    mapper = cfg["MAPPER_NAME"]
    mp = cfg["MOUNT_POINT"]
    uid = int(cfg["_UID"])
    gid = int(cfg["_GID"])

    if not Path(img).is_file():
        emit({"ok": False, "error": f"Chưa có file ảnh LUKS2: {img}"}, 1)

    if not is_mapper_open(mapper):
        if method == "fido2":
            if not has_fido2_token(img):
                emit({"ok": False, "error": "a.img chưa được đăng ký khóa FIDO2. Hãy bấm 'Đăng ký FIDO2' trước."}, 1)
            proc = run_cmd([
                "cryptsetup", "open",
                "--type", "luks2",
                "--disable-keyring",
                "--token-only",
                img,
                mapper,
            ])
        elif method == "passphrase":
            pw = sys.stdin.buffer.read()
            if not pw:
                emit({"ok": False, "error": "Mật khẩu trống."}, 1)
            # Strip only trailing newline if present
            pw = pw.rstrip(b"\r\n")
            proc = run_cmd(
                [
                    "cryptsetup", "open",
                    "--type", "luks2",
                    "--disable-keyring",
                    "--key-file=-",
                    img,
                    mapper,
                ],
                input_bytes=pw,
            )
        else:
            emit({"ok": False, "error": f"Phương thức mở khóa không hợp lệ: {method}"}, 1)

        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            emit({"ok": False, "error": err or "Không thể mở khóa LUKS2."}, 1)

    ok, err = mount_mapper(mapper, mp, uid, gid)
    if not ok:
        # Close mapper again if mount failed so key doesn't sit in RAM
        run_cmd(["cryptsetup", "close", mapper])
        emit({"ok": False, "error": err}, 1)

    status = get_status(cfg)
    status["message"] = "Đã mở khóa LUKS2 thành công."
    emit(status)


def drop_caches() -> None:
    try:
        run_cmd(["sync"])
        Path("/proc/sys/vm/drop_caches").write_text("3\n", encoding="utf-8")
    except OSError:
        pass


def get_mapper_mounts(mapper_name: str, mount_point: str) -> list[str]:
    """Return all active mount points for the configured mount_point or /dev/mapper/<mapper_name>."""
    targets: list[str] = []
    seen: set[str] = set()
    dev_real = os.path.realpath(f"/dev/mapper/{mapper_name}") if Path(f"/dev/mapper/{mapper_name}").exists() else ""
    mp_real = os.path.realpath(mount_point)
    try:
        with open("/proc/mounts", "r", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 2:
                    continue
                src, dst = parts[0], parts[1]
                src_real = os.path.realpath(src) if src.startswith("/") else src
                dst_real = os.path.realpath(dst)
                if (
                    dst_real == mp_real
                    or src == f"/dev/mapper/{mapper_name}"
                    or (dev_real and src_real == dev_real)
                ):
                    if dst_real not in seen:
                        seen.add(dst_real)
                        targets.append(dst_real)
    except OSError:
        pass
    return targets


def cmd_lock(cfg: dict, force_lazy: bool = False) -> None:
    mapper = cfg["MAPPER_NAME"]
    mp = cfg["MOUNT_POINT"]
    errors: list[str] = []

    run_cmd(["sync"])

    for target_mp in get_mapper_mounts(mapper, mp):
        unmounted = False
        for attempt in range(4):
            proc = run_cmd(["umount", target_mp])
            if proc.returncode == 0:
                unmounted = True
                break
            time.sleep(0.25)

        if not unmounted and force_lazy:
            proc = run_cmd(["umount", "-l", target_mp])
            unmounted = proc.returncode == 0

        if not unmounted:
            holder = ""
            if shutil.which("fuser"):
                fp = run_cmd(["fuser", "-m", target_mp])
                holder = fp.stdout.decode("utf-8", errors="replace").strip()
            msg = f"Không thể unmount {target_mp} vì có tiến trình đang dùng"
            if holder:
                msg += f" (PID: {holder})"
            errors.append(msg)

    if is_mapper_open(mapper):
        closed = False
        for attempt in range(4):
            proc = run_cmd(["cryptsetup", "close", mapper])
            if proc.returncode == 0:
                closed = True
                break
            time.sleep(0.25)
        if not closed:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            errors.append(err or "Không thể đóng cryptsetup mapper.")

    # Detach unused loop devices and flush kernel page/dentry/inode caches
    if shutil.which("losetup"):
        run_cmd(["losetup", "-D"])
    drop_caches()

    status = get_status(cfg)
    if errors or status["mapper_open"] or status["mounted"]:
        status["ok"] = False
        status["error"] = "; ".join(errors) if errors else "Container vẫn chưa đóng hoàn toàn."
        emit(status, 1)

    status["message"] = "Đã đóng hẳn LUKS2, gỡ loop device, xóa khóa khỏi dm-crypt RAM và xóa page cache."
    emit(status)


def cmd_init(cfg: dict, size_mb: int) -> None:
    img = cfg["IMAGE_PATH"]
    mapper = cfg["MAPPER_NAME"]
    mp = cfg["MOUNT_POINT"]
    uid = int(cfg["_UID"])
    gid = int(cfg["_GID"])

    if size_mb < 32 or size_mb > 4096:
        emit({"ok": False, "error": "Kích thước hợp lệ: từ 32 MB đến 4096 MB."}, 1)

    if Path(img).exists():
        emit({"ok": False, "error": f"File đã tồn tại: {img}. Hãy di chuyển hoặc xóa thủ công nếu muốn tạo lại."}, 1)

    recovery_pw = sys.stdin.buffer.read().rstrip(b"\r\n")
    if len(recovery_pw) < 8:
        emit({"ok": False, "error": "Mật khẩu khôi phục phải có ít nhất 8 ký tự."}, 1)

    img_parent = Path(img).parent
    img_parent.mkdir(parents=True, exist_ok=True)
    os.chown(img_parent, uid, gid)

    # Create sparse image file owned by user
    with open(img, "wb") as f:
        f.truncate(size_mb * 1024 * 1024)
    os.chown(img, uid, gid)
    os.chmod(img, 0o600)

    # Format as LUKS2 with maximum practical hardening (AES-XTS-512, SHA-512, 4K sector, Argon2id 1GiB/5s)
    fmt = run_cmd(
        [
            "cryptsetup", "luksFormat",
            "--type", "luks2",
            "--cipher", "aes-xts-plain64",
            "--key-size", "512",
            "--hash", "sha512",
            "--sector-size", "4096",
            "--pbkdf", "argon2id",
            "--iter-time", "5000",
            "--pbkdf-memory", "1048576",
            "--pbkdf-parallel", "4",
            "--batch-mode",
            "--key-file=-",
            img,
        ],
        input_bytes=recovery_pw,
    )
    if fmt.returncode != 0:
        Path(img).unlink(missing_ok=True)
        emit({"ok": False, "error": fmt.stderr.decode("utf-8", errors="replace").strip() or "Lỗi luksFormat."}, 1)

    # Open container (without kernel keyring) to format ext4 and prepare mount directory owned by user
    op = run_cmd(
        [
            "cryptsetup", "open",
            "--type", "luks2",
            "--disable-keyring",
            "--key-file=-",
            img,
            mapper,
        ],
        input_bytes=recovery_pw,
    )
    if op.returncode != 0:
        emit({"ok": False, "error": op.stderr.decode("utf-8", errors="replace").strip() or "Lỗi mở LUKS2 sau khi tạo."}, 1)

    try:
        dev = f"/dev/mapper/{mapper}"
        mk = run_cmd(["mkfs.ext4", "-F", "-q", "-L", "KPXC_KEYVAULT", dev])
        if mk.returncode != 0:
            emit({"ok": False, "error": mk.stderr.decode("utf-8", errors="replace").strip() or "Lỗi mkfs.ext4."}, 1)

        ok, err = mount_mapper(mapper, mp, uid, gid)
        if not ok:
            emit({"ok": False, "error": err}, 1)

        os.chown(mp, uid, gid)
        os.chmod(mp, 0o700)
        run_cmd(["sync"])
    except Exception as exc:
        run_cmd(["umount", "-l", mp])
        run_cmd(["cryptsetup", "close", mapper])
        emit({"ok": False, "error": f"Lỗi khi khởi tạo filesystem: {exc}"}, 1)

    status = get_status(cfg)
    status["message"] = "Đã tạo a.img (LUKS2)! Hãy tự tạo keyfile bằng GUI của KeePassXC vào thư mục mount."
    emit(status)


def cmd_enroll_fido2(cfg: dict, with_pin: bool, with_up: bool) -> None:
    img = cfg["IMAGE_PATH"]
    if not Path(img).is_file():
        emit({"ok": False, "error": f"Chưa có file {img}."}, 1)

    cmd = ["systemd-cryptenroll", "--fido2-device=auto"]
    cmd.append(f"--fido2-with-client-pin={'true' if with_pin else 'false'}")
    cmd.append(f"--fido2-with-user-presence={'true' if with_up else 'false'}")
    cmd.append(img)

    # Note: systemd-cryptenroll handles interactive passphrase/PIN/touch on tty
    # If invoked from GUI without TTY, prefer running it in a terminal window.
    proc = run_cmd(cmd)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        emit({"ok": False, "error": err or "Không thể đăng ký FIDO2."}, 1)

    status = get_status(cfg)
    status["message"] = "Đã đăng ký khóa FIDO2 vào a.img thành công."
    emit(status)


def main() -> None:
    parser = argparse.ArgumentParser(description="LUKS KeyVault privileged helper")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status")

    p_unlock = sub.add_parser("unlock")
    p_unlock.add_argument("--method", choices=["fido2", "passphrase"], default="fido2")

    p_lock = sub.add_parser("lock")
    p_lock.add_argument("--force-lazy", action="store_true")

    p_init = sub.add_parser("init")
    p_init.add_argument("--size-mb", type=int, default=32)

    p_enroll = sub.add_parser("enroll-fido2")
    p_enroll.add_argument("--with-pin", action="store_true")
    p_enroll.add_argument("--no-up", action="store_true")

    args = parser.parse_args()
    ensure_root()
    cfg = load_config()

    if args.command == "status":
        cmd_status(cfg)
    elif args.command == "unlock":
        cmd_unlock(cfg, args.method)
    elif args.command == "lock":
        cmd_lock(cfg, args.force_lazy)
    elif args.command == "init":
        cmd_init(cfg, args.size_mb)
    elif args.command == "enroll-fido2":
        cmd_enroll_fido2(cfg, args.with_pin, not args.no_up)


if __name__ == "__main__":
    main()
