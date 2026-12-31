#!/usr/bin/env python3
"""Root helper for the LUKS KeyVault.

The encrypted image and mount point use fixed, root-managed locations. The
helper refuses symlinks and never changes ownership of a path supplied by the
desktop user.
"""

import argparse
import json
import os
import pwd
import re
import stat
import subprocess
import sys
import time
from pathlib import Path

CONFIG_PATH = Path("/etc/luks-keyvault.conf")
SAFE_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,48}$")
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
FILE_NOFOLLOW = os.O_NOFOLLOW | os.O_CLOEXEC


def emit(payload: dict, exit_code: int = 0) -> None:
    print(json.dumps(payload, ensure_ascii=False))
    raise SystemExit(exit_code)


def run_cmd(
    cmd: list[str],
    input_bytes: bytes | None = None,
    pass_fds: tuple[int, ...] = (),
) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        input=input_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        pass_fds=pass_fds,
        close_fds=True,
    )


def open_root_dir_chain(path: str, create: bool = False, leaf_mode: int = 0o755) -> int:
    """Open an absolute directory one component at a time, rejecting symlinks.

    Every component must be root-owned and not writable by group or others.
    Created components are root-owned. The returned descriptor owns the final
    directory and remains stable if a path is renamed elsewhere.
    """
    if not os.path.isabs(path) or os.path.normpath(path) != path:
        raise ValueError("Đường dẫn thư mục phải là đường dẫn tuyệt đối đã chuẩn hóa.")
    parts = [part for part in path.split(os.sep) if part]
    fd = os.open(os.sep, DIR_FLAGS)
    try:
        for index, part in enumerate(parts):
            final = index == len(parts) - 1
            try:
                next_fd = os.open(part, DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                mode = leaf_mode if final else 0o755
                os.mkdir(part, mode, dir_fd=fd)
                next_fd = os.open(part, DIR_FLAGS, dir_fd=fd)
                os.fchown(next_fd, 0, 0)
                os.fchmod(next_fd, mode)
            st = os.fstat(next_fd)
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != 0 or (st.st_mode & 0o022):
                os.close(next_fd)
                raise PermissionError(f"Thư mục không an toàn hoặc không thuộc root: {path}")
            os.close(fd)
            fd = next_fd
        return fd
    except Exception:
        os.close(fd)
        raise


def expected_paths(uid: int) -> tuple[str, str]:
    return (
        f"/var/lib/luks-keyvault/{uid}/a.img",
        f"/run/luks-keyvault/{uid}/mnt",
    )


def load_config() -> dict:
    try:
        st = CONFIG_PATH.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or (st.st_mode & 0o022):
            emit({"ok": False, "error": f"Cấu hình không an toàn: {CONFIG_PATH}."}, 1)
        cfg: dict[str, str] = {}
        for raw_line in CONFIG_PATH.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            cfg[key.strip()] = value.strip()
    except OSError as exc:
        emit({"ok": False, "error": f"Không đọc được cấu hình {CONFIG_PATH}: {exc}"}, 1)

    for key in ("USER", "IMAGE_PATH", "MAPPER_NAME", "MOUNT_POINT"):
        if not cfg.get(key):
            emit({"ok": False, "error": f"Thiếu trường {key} trong {CONFIG_PATH}."}, 1)
    if not SAFE_NAME_RE.fullmatch(cfg["MAPPER_NAME"]):
        emit({"ok": False, "error": "MAPPER_NAME không hợp lệ."}, 1)
    try:
        pw = pwd.getpwnam(cfg["USER"])
    except KeyError:
        emit({"ok": False, "error": f"User không tồn tại: {cfg['USER']}"}, 1)

    image_path, mount_point = expected_paths(pw.pw_uid)
    if cfg["IMAGE_PATH"] != image_path or cfg["MOUNT_POINT"] != mount_point:
        emit({"ok": False, "error": "Đường dẫn trong cấu hình không khớp vị trí được bảo vệ."}, 1)
    if cfg["MAPPER_NAME"] != "kpxc_keyvault":
        emit({"ok": False, "error": "MAPPER_NAME không khớp cấu hình được bảo vệ."}, 1)
    cfg["_UID"] = str(pw.pw_uid)
    cfg["_GID"] = str(pw.pw_gid)
    cfg["_HOME"] = pw.pw_dir
    return cfg


def ensure_image_parent(uid: int) -> int:
    base_fd = open_root_dir_chain("/var/lib", create=False)
    try:
        try:
            parent_fd = os.open("luks-keyvault", DIR_FLAGS, dir_fd=base_fd)
        except FileNotFoundError:
            os.mkdir("luks-keyvault", 0o700, dir_fd=base_fd)
            parent_fd = os.open("luks-keyvault", DIR_FLAGS, dir_fd=base_fd)
            os.fchown(parent_fd, 0, 0)
            os.fchmod(parent_fd, 0o700)
        st = os.fstat(parent_fd)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != 0 or (st.st_mode & 0o022):
            os.close(parent_fd)
            raise PermissionError("/var/lib/luks-keyvault không an toàn.")
        name = str(uid)
        try:
            user_fd = os.open(name, DIR_FLAGS, dir_fd=parent_fd)
        except FileNotFoundError:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
            user_fd = os.open(name, DIR_FLAGS, dir_fd=parent_fd)
            os.fchown(user_fd, 0, 0)
            os.fchmod(user_fd, 0o700)
        st = os.fstat(user_fd)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != 0 or (st.st_mode & 0o077):
            os.close(user_fd)
            raise PermissionError("Thư mục ảnh LUKS không an toàn.")
        return user_fd
    finally:
        os.close(base_fd)


def open_image(cfg: dict, create: bool = False) -> int:
    uid = int(cfg["_UID"])
    parent_fd = ensure_image_parent(uid)
    try:
        flags = os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW
        if create:
            flags |= os.O_CREAT | os.O_EXCL
        else:
            flags = os.O_RDONLY | FILE_NOFOLLOW
        fd = os.open("a.img", flags, 0o600, dir_fd=parent_fd)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or (st.st_mode & 0o077):
            os.close(fd)
            raise PermissionError("File ảnh LUKS không an toàn.")
        if create:
            os.fchown(fd, 0, 0)
            os.fchmod(fd, 0o600)
        return fd
    finally:
        os.close(parent_fd)


def ensure_mount_dir(uid: int, gid: int) -> None:
    parent_fd = open_root_dir_chain(f"/run/luks-keyvault/{uid}", create=True, leaf_mode=0o711)
    try:
        try:
            mount_fd = os.open("mnt", DIR_FLAGS, dir_fd=parent_fd)
        except FileNotFoundError:
            os.mkdir("mnt", 0o700, dir_fd=parent_fd)
            mount_fd = os.open("mnt", DIR_FLAGS, dir_fd=parent_fd)
        try:
            st = os.fstat(mount_fd)
            if not stat.S_ISDIR(st.st_mode):
                raise PermissionError("Mount point không phải thư mục.")
            os.fchown(mount_fd, uid, gid)
            os.fchmod(mount_fd, 0o700)
        finally:
            os.close(mount_fd)
    finally:
        os.close(parent_fd)


def mapper_device(mapper_name: str) -> str:
    return f"/dev/mapper/{mapper_name}"


def is_mapper_open(mapper_name: str) -> bool:
    return Path(mapper_device(mapper_name)).exists()


def unescape_mount_field(value: str) -> str:
    return value.replace("\\040", " ").replace("\\011", "\t").replace("\\012", "\n").replace("\\134", "\\")


def mount_records() -> list[tuple[str, str]]:
    records: list[tuple[str, str]] = []
    try:
        with open("/proc/mounts", "r", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    records.append((unescape_mount_field(parts[0]), unescape_mount_field(parts[1])))
    except OSError:
        pass
    return records


def mapper_mounts(mapper_name: str) -> list[str]:
    expected = mapper_device(mapper_name)
    expected_real = os.path.realpath(expected)
    points: list[str] = []
    for source, target in mount_records():
        if source == expected or (source.startswith("/") and os.path.realpath(source) == expected_real):
            if target not in points:
                points.append(target)
    return points


def mounted_at_mountpoint(mapper_name: str, mount_point: str) -> tuple[bool, bool]:
    wanted = os.path.realpath(mount_point)
    expected = mapper_device(mapper_name)
    expected_real = os.path.realpath(expected)
    found_expected = False
    found_other = False
    for source, target in mount_records():
        if os.path.realpath(target) == wanted:
            is_expected = source == expected or (source.startswith("/") and os.path.realpath(source) == expected_real)
            found_expected = found_expected or is_expected
            found_other = found_other or not is_expected
    if found_expected and not found_other:
        return True, True
    return False, found_expected or found_other


def has_fido2_token(cfg: dict) -> bool:
    try:
        fd = open_image(cfg)
    except (OSError, ValueError):
        return False
    try:
        proc = run_cmd(["cryptsetup", "luksDump", "--dump-json-metadata", f"/proc/self/fd/{fd}"], pass_fds=(fd,))
    finally:
        os.close(fd)
    if proc.returncode != 0:
        return False
    try:
        meta = json.loads(proc.stdout.decode("utf-8", errors="replace"))
        return any(token.get("type") == "systemd-fido2" for token in meta.get("tokens", {}).values())
    except (ValueError, AttributeError):
        return False


def get_status(cfg: dict) -> dict:
    try:
        fd = open_image(cfg)
        os.close(fd)
        image_exists = True
    except (OSError, ValueError):
        image_exists = False
    mapper = cfg["MAPPER_NAME"]
    mounted, mount_conflict = mounted_at_mountpoint(mapper, cfg["MOUNT_POINT"])
    return {
        "ok": True,
        "image_path": cfg["IMAGE_PATH"],
        "mapper_name": mapper,
        "mount_point": cfg["MOUNT_POINT"],
        "image_exists": image_exists,
        "mapper_open": is_mapper_open(mapper),
        "mounted": mounted,
        "mount_conflict": mount_conflict and not mounted,
        "fido2_enrolled": has_fido2_token(cfg) if image_exists else False,
    }


def mount_mapper(cfg: dict) -> tuple[bool, str]:
    uid, gid = int(cfg["_UID"]), int(cfg["_GID"])
    mount_point = cfg["MOUNT_POINT"]
    mounted, occupied = mounted_at_mountpoint(cfg["MAPPER_NAME"], mount_point)
    if mounted:
        return True, ""
    if occupied:
        return False, "Mount point đang bị filesystem khác sử dụng; không tháo mount đó."
    ensure_mount_dir(uid, gid)
    proc = run_cmd([
        "mount", "-o", "nodev,nosuid,noexec,noatime",
        mapper_device(cfg["MAPPER_NAME"]), mount_point,
    ])
    if proc.returncode != 0:
        return False, proc.stderr.decode("utf-8", errors="replace").strip() or "Lỗi mount."
    # The runtime parent is root-owned and not writable by the user, so the
    # mountpoint itself cannot be swapped between validation and this update.
    os.chown(mount_point, uid, gid)
    os.chmod(mount_point, 0o700)
    return True, ""


def cmd_status(cfg: dict) -> None:
    emit(get_status(cfg))


def cmd_unlock(cfg: dict, method: str) -> None:
    mapper = cfg["MAPPER_NAME"]
    try:
        fd = open_image(cfg)
    except (OSError, ValueError) as exc:
        emit({"ok": False, "error": f"Không mở được ảnh LUKS an toàn: {exc}"}, 1)
    try:
        if not is_mapper_open(mapper):
            image_arg = f"/proc/self/fd/{fd}"
            if method == "fido2":
                if not has_fido2_token(cfg):
                    emit({"ok": False, "error": "Ảnh chưa có token FIDO2."}, 1)
                proc = run_cmd([
                    "cryptsetup", "open", "--type", "luks2", "--disable-keyring",
                    "--token-only", image_arg, mapper,
                ], pass_fds=(fd,))
            elif method == "passphrase":
                pw = sys.stdin.buffer.read(4097).rstrip(b"\r\n")
                if not pw or len(pw) > 4096:
                    emit({"ok": False, "error": "Mật khẩu trống hoặc vượt quá giới hạn."}, 1)
                proc = run_cmd([
                    "cryptsetup", "open", "--type", "luks2", "--disable-keyring",
                    "--key-file=-", image_arg, mapper,
                ], input_bytes=pw, pass_fds=(fd,))
                pw = b"\0" * len(pw)
            else:
                emit({"ok": False, "error": "Phương thức mở khóa không hợp lệ."}, 1)
            if proc.returncode != 0:
                err = proc.stderr.decode("utf-8", errors="replace").strip()
                emit({"ok": False, "error": err or "Không thể mở khóa LUKS2."}, 1)
    finally:
        os.close(fd)

    ok, err = mount_mapper(cfg)
    if not ok:
        if not mapper_mounts(mapper):
            run_cmd(["cryptsetup", "close", mapper])
        emit({"ok": False, "error": err}, 1)
    status = get_status(cfg)
    status["message"] = "Đã mở khóa LUKS2 thành công."
    emit(status)


def cmd_lock(cfg: dict) -> None:
    mapper = cfg["MAPPER_NAME"]
    errors: list[str] = []
    run_cmd(["sync"])
    for target in mapper_mounts(mapper):
        unmounted = False
        for _ in range(8):
            proc = run_cmd(["umount", target])
            if proc.returncode == 0:
                unmounted = True
                break
            time.sleep(0.25)
        if not unmounted:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            errors.append(f"Không thể tháo mount {target}: {err or 'đang được sử dụng'}")

    if not errors and is_mapper_open(mapper):
        closed = False
        for _ in range(8):
            proc = run_cmd(["cryptsetup", "close", mapper])
            if proc.returncode == 0:
                closed = True
                break
            time.sleep(0.25)
        if not closed:
            errors.append(proc.stderr.decode("utf-8", errors="replace").strip() or "Không thể đóng mapper.")

    status = get_status(cfg)
    if errors or status["mapper_open"] or status["mounted"]:
        status["ok"] = False
        status["error"] = "; ".join(errors) if errors else "Container vẫn chưa đóng hoàn toàn."
        emit(status, 1)
    status["message"] = "Đã unmount vault và đóng mapper LUKS2."
    emit(status)


def cmd_init(cfg: dict, size_mb: int) -> None:
    if size_mb < 32 or size_mb > 4096:
        emit({"ok": False, "error": "Kích thước hợp lệ: từ 32 MB đến 4096 MB."}, 1)
    if is_mapper_open(cfg["MAPPER_NAME"]):
        emit({"ok": False, "error": "Mapper đang mở; hãy khóa vault trước khi tạo."}, 1)
    try:
        fd = open_image(cfg, create=True)
    except FileExistsError:
        emit({"ok": False, "error": f"File đã tồn tại: {cfg['IMAGE_PATH']}"}, 1)
    except (OSError, ValueError) as exc:
        emit({"ok": False, "error": f"Không thể tạo ảnh ở vị trí an toàn: {exc}"}, 1)

    recovery_pw = sys.stdin.buffer.read(4097).rstrip(b"\r\n")
    if len(recovery_pw) < 12 or len(recovery_pw) > 4096:
        os.close(fd)
        # The fixed root-owned file is only removed when this invocation created it.
        parent_fd = ensure_image_parent(int(cfg["_UID"]))
        try:
            os.unlink("a.img", dir_fd=parent_fd)
        finally:
            os.close(parent_fd)
        emit({"ok": False, "error": "Mật khẩu khôi phục phải dài từ 12 đến 4096 byte."}, 1)

    try:
        os.ftruncate(fd, size_mb * 1024 * 1024)
        image_arg = f"/proc/self/fd/{fd}"
        fmt = run_cmd([
            "cryptsetup", "luksFormat", "--type", "luks2",
            "--cipher", "aes-xts-plain64", "--key-size", "512",
            "--hash", "sha512", "--sector-size", "4096",
            "--pbkdf", "argon2id", "--iter-time", "5000",
            "--pbkdf-memory", "1048576", "--pbkdf-parallel", "4",
            "--batch-mode", "--key-file=-", image_arg,
        ], input_bytes=recovery_pw, pass_fds=(fd,))
        if fmt.returncode != 0:
            emit({"ok": False, "error": fmt.stderr.decode("utf-8", errors="replace").strip() or "Lỗi luksFormat."}, 1)

        opened = run_cmd([
            "cryptsetup", "open", "--type", "luks2", "--disable-keyring",
            "--key-file=-", image_arg, cfg["MAPPER_NAME"],
        ], input_bytes=recovery_pw, pass_fds=(fd,))
        recovery_pw = b"\0" * len(recovery_pw)
        if opened.returncode != 0:
            emit({"ok": False, "error": opened.stderr.decode("utf-8", errors="replace").strip() or "Lỗi mở LUKS2 sau khi tạo."}, 1)
    finally:
        os.close(fd)

    mk = run_cmd(["mkfs.ext4", "-F", "-q", "-L", "KPXC_KEYVAULT", mapper_device(cfg["MAPPER_NAME"])])
    if mk.returncode != 0:
        run_cmd(["cryptsetup", "close", cfg["MAPPER_NAME"]])
        emit({"ok": False, "error": mk.stderr.decode("utf-8", errors="replace").strip() or "Lỗi mkfs.ext4."}, 1)
    ok, err = mount_mapper(cfg)
    if not ok:
        run_cmd(["cryptsetup", "close", cfg["MAPPER_NAME"]])
        emit({"ok": False, "error": err}, 1)
    status = get_status(cfg)
    status["message"] = "Đã tạo và mở vault. Hãy tạo keyfile trong KeePassXC tại mount point hiển thị."
    emit(status)


def main() -> None:
    parser = argparse.ArgumentParser(description="LUKS KeyVault privileged helper")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    unlock = sub.add_parser("unlock")
    unlock.add_argument("--method", choices=["fido2", "passphrase"], default="fido2")
    sub.add_parser("lock")
    init = sub.add_parser("init")
    init.add_argument("--size-mb", type=int, default=32)
    args = parser.parse_args()
    if os.geteuid() != 0:
        emit({"ok": False, "error": "Helper cần quyền root (pkexec)."}, 1)
    cfg = load_config()
    if args.command == "status":
        cmd_status(cfg)
    elif args.command == "unlock":
        cmd_unlock(cfg, args.method)
    elif args.command == "lock":
        cmd_lock(cfg)
    elif args.command == "init":
        cmd_init(cfg, args.size_mb)


if __name__ == "__main__":
    main()
