#!/usr/bin/python3 -I
"""
Hardened privileged helper for LUKS KeyVault.
Installed to /usr/local/libexec/luks-keyvault-helper (owned by root:root, mode 0755).
Invoked via pkexec or root systemd sleep/shutdown services.

Security hardening:
- Runs in Python isolated mode (-I) with sanitized PATH/env.
- Disables core dumps (RLIMIT_CORE=0) and non-root ptrace (PR_SET_DUMPABLE=0).
- Enforces root-owned, symlink-free ancestor chains for /etc/luks-keyvault.conf,
  IMAGE_PATH, and MOUNT_POINT (eliminating symlink/TOCTOU privilege escalation).
- Verifies PKEXEC_UID against configured USER.
- Serializes privileged operations with an exclusive flock (/run/luks-keyvault.lock).
- Supports FIDO2 PIN unlocking securely over an isolated no-echo PTY.
- Zeroizes mutable secret bytearrays in memory immediately after use.
- Replaces lazy unmount with targeted user-holder termination + cryptsetup luksSuspend
  anti-cold-boot failsafe, and detaches only the vault's specific loop device(s).
"""

import argparse
import ctypes
import fcntl
import json
import os
import pty
import pwd
import re
import resource
import select
import signal
import stat
import subprocess
import sys
import termios
import time
from pathlib import Path

CONFIG_PATH = Path("/etc/luks-keyvault.conf")
LOCKFILE_PATH = "/run/luks-keyvault.lock"

SAFE_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
SAFE_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,48}$")
SAFE_PATH_RE = re.compile(r"^/[a-zA-Z0-9_./-]+$")
SAFE_FIDO2_DEV_RE = re.compile(r"^(auto|/dev/hidraw[0-9]{1,4})$")
SAFE_LOOP_RE = re.compile(r"^/dev/loop[0-9]+$")

SAFE_BIN_DIRS = ("/usr/sbin", "/usr/bin", "/sbin", "/bin")
SAFE_ENV = {
    "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
    "LC_ALL": "C.UTF-8",
    "LANG": "C.UTF-8",
}

PR_SET_DUMPABLE = 4


def harden_process() -> None:
    os.umask(0o077)
    try:
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (OSError, ValueError):
        pass
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0)
    except Exception:
        pass


def zeroize_bytearray(buf: bytearray | None) -> None:
    if buf is None or len(buf) == 0:
        return
    try:
        c_buf = (ctypes.c_char * len(buf)).from_buffer(buf)
        ctypes.memset(ctypes.addressof(c_buf), 0, len(buf))
    except Exception:
        for i in range(len(buf)):
            buf[i] = 0


def emit(payload: dict, exit_code: int = 0) -> None:
    print(json.dumps(payload, ensure_ascii=False))
    sys.exit(exit_code)


def resolve_bin(name: str) -> str:
    for d in SAFE_BIN_DIRS:
        candidate = os.path.join(d, name)
        try:
            st = os.stat(candidate)
        except OSError:
            continue
        if (
            stat.S_ISREG(st.st_mode)
            and st.st_uid == 0
            and (st.st_mode & 0o022) == 0
            and os.access(candidate, os.X_OK)
        ):
            return candidate
    emit({"ok": False, "error": f"Không tìm thấy binary hệ thống hợp lệ: {name}"}, 1)
    raise AssertionError("unreachable")


def run_cmd(
    cmd: list[str],
    input_bytes: bytes | None = None,
    check: bool = False,
    timeout: int | None = 60,
) -> subprocess.CompletedProcess:
    resolved = [resolve_bin(cmd[0])] + cmd[1:]
    return subprocess.run(
        resolved,
        input=input_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=check,
        env=SAFE_ENV,
        timeout=timeout,
    )


def run_cryptsetup_with_pty_pin(
    cmd: list[str],
    pin_buf: bytearray,
    timeout: int = 75,
) -> tuple[int, str]:
    """Run cryptsetup in a private no-echo PTY so FIDO2 clientPin prompts work securely."""
    resolved = [resolve_bin(cmd[0])] + cmd[1:]
    master_fd, slave_fd = pty.openpty()
    output_chunks: list[bytes] = []
    proc: subprocess.Popen | None = None

    try:
        # Disable ECHO so the FIDO2 PIN is never echoed back into master_fd
        attrs = termios.tcgetattr(slave_fd)
        attrs[3] &= ~termios.ECHO
        termios.tcsetattr(slave_fd, termios.TCSANOW, attrs)

        def setup_ctty() -> None:
            os.setsid()
            fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)

        proc = subprocess.Popen(
            resolved,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
            preexec_fn=setup_ctty,
            env=SAFE_ENV,
        )
        os.close(slave_fd)
        slave_fd = -1

        deadline = time.monotonic() + timeout
        pin_sent = False
        sent_offset = 0

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                proc.kill()
                proc.wait()
                return 124, "Quá thời gian chờ xác thực FIDO2 (timeout)."

            wait_slice = min(0.25, remaining)
            rlist, _, _ = select.select([master_fd], [], [], wait_slice)
            if rlist:
                try:
                    data = os.read(master_fd, 4096)
                except OSError:
                    data = b""
                if data:
                    output_chunks.append(data)
                    combined = b"".join(output_chunks)
                    if not pin_sent:
                        lower = combined.lower()
                        if b"pin" in lower or lower.rstrip().endswith(b":"):
                            payload = bytearray(pin_buf)
                            payload.append(0x0A)
                            try:
                                os.write(master_fd, payload)
                            finally:
                                zeroize_bytearray(payload)
                                zeroize_bytearray(pin_buf)
                            pin_sent = True
                            sent_offset = len(combined)
                    else:
                        # Never retry PIN automatically (protects FIDO2 key PIN retry counter)
                        after_send = combined[sent_offset:].lower()
                        if b"pin" in after_send and after_send.rstrip().endswith(b":"):
                            try:
                                os.write(master_fd, b"\x04")
                            except OSError:
                                pass
                elif proc.poll() is not None:
                    break
            else:
                if proc.poll() is not None:
                    # Drain any remaining bytes
                    while True:
                        r2, _, _ = select.select([master_fd], [], [], 0.05)
                        if not r2:
                            break
                        try:
                            extra = os.read(master_fd, 4096)
                        except OSError:
                            break
                        if not extra:
                            break
                        output_chunks.append(extra)
                    break

        rc = proc.wait()
        text = b"".join(output_chunks).decode("utf-8", errors="replace").strip()
        return rc, text
    finally:
        zeroize_bytearray(pin_buf)
        if slave_fd >= 0:
            try:
                os.close(slave_fd)
            except OSError:
                pass
        try:
            os.close(master_fd)
        except OSError:
            pass
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=3)
            except Exception:
                pass


def ensure_root() -> None:
    if os.geteuid() != 0:
        emit({"ok": False, "error": "Helper này cần quyền root (chạy qua pkexec)."}, 1)


def acquire_lockfile() -> int:
    fd = os.open(LOCKFILE_PATH, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or (st.st_mode & 0o077) != 0:
        os.close(fd)
        emit({"ok": False, "error": f"Lockfile không an toàn: {LOCKFILE_PATH}"}, 1)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def validate_strict_path_syntax(path_str: str, label: str) -> None:
    if not path_str or not SAFE_PATH_RE.match(path_str):
        emit({"ok": False, "error": f"{label} chứa ký tự không hợp lệ hoặc không phải đường dẫn tuyệt đối."}, 1)
    if path_str == "/" or path_str.endswith("/"):
        emit({"ok": False, "error": f"{label} không hợp lệ."}, 1)
    parts = path_str.split("/")
    if any(part in ("", ".", "..") for part in parts[1:]):
        emit({"ok": False, "error": f"{label} không được chứa '..' hoặc '//'."}, 1)
    if os.path.normpath(path_str) != path_str:
        emit({"ok": False, "error": f"{label} phải ở dạng chuẩn hóa."}, 1)


def validate_root_owned_ancestors(
    path_str: str,
    label: str,
    check_target: bool = True,
    allow_missing_tail: bool = False,
) -> None:
    """Ensure every path component from '/' down is NOT a symlink, owned by root, and not g+w/o+w."""
    validate_strict_path_syntax(path_str, label)
    parts = path_str.strip("/").split("/")
    limit = len(parts) if check_target else len(parts) - 1
    current = ""

    for idx in range(limit):
        current = f"{current}/{parts[idx]}"
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            if allow_missing_tail:
                return
            emit({"ok": False, "error": f"Không tồn tại thành phần đường dẫn {label}: {current}"}, 1)
        except OSError as exc:
            emit({"ok": False, "error": f"Không thể kiểm tra {label} ({current}): {exc}"}, 1)

        if stat.S_ISLNK(st.st_mode):
            emit({"ok": False, "error": f"Từ chối symlink không an toàn trong {label}: {current}"}, 1)
        if st.st_uid != 0:
            emit(
                {
                    "ok": False,
                    "error": f"{label} phải nằm hoàn toàn trong thư mục thuộc root ({current} không thuộc root).",
                },
                1,
            )
        if (st.st_mode & 0o022) != 0 or (st.st_mode & stat.S_ISVTX) != 0:
            emit(
                {
                    "ok": False,
                    "error": f"Thư mục không an toàn (group/other writable hoặc sticky) trong {label}: {current}",
                },
                1,
            )
        if idx < len(parts) - 1 and not stat.S_ISDIR(st.st_mode):
            emit({"ok": False, "error": f"Thành phần cha của {label} không phải thư mục: {current}"}, 1)


def validate_existing_image(image_path: str) -> None:
    validate_root_owned_ancestors(image_path, "IMAGE_PATH", check_target=True, allow_missing_tail=False)
    st = os.lstat(image_path)
    if not stat.S_ISREG(st.st_mode):
        emit({"ok": False, "error": f"IMAGE_PATH không phải regular file: {image_path}"}, 1)
    if st.st_uid != 0 or (st.st_mode & 0o077) != 0:
        emit(
            {
                "ok": False,
                "error": f"IMAGE_PATH phải thuộc root:root với quyền 0600 ({image_path}).",
            },
            1,
        )


def unescape_proc_mount_field(val: str) -> str:
    return (
        val.replace("\\040", " ")
        .replace("\\011", "\t")
        .replace("\\012", "\n")
        .replace("\\134", "\\")
    )


def load_config() -> dict:
    validate_root_owned_ancestors(str(CONFIG_PATH), "CONFIG_PATH", check_target=True, allow_missing_tail=False)
    try:
        fd = os.open(str(CONFIG_PATH), os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        emit({"ok": False, "error": f"Không thể mở cấu hình {CONFIG_PATH}: {exc}"}, 1)

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or (st.st_mode & 0o022) != 0:
            emit({"ok": False, "error": f"Quyền tệp cấu hình {CONFIG_PATH} không an toàn."}, 1)
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            fd = -1
            raw_text = f.read(65536)
    finally:
        if fd >= 0:
            os.close(fd)

    allowed_keys = {"USER", "IMAGE_PATH", "MAPPER_NAME", "MOUNT_POINT"}
    cfg: dict[str, str] = {}
    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            emit({"ok": False, "error": f"Dòng cấu hình không hợp lệ trong {CONFIG_PATH}."}, 1)
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k not in allowed_keys:
            emit({"ok": False, "error": f"Khóa không được phép trong {CONFIG_PATH}: {k}"}, 1)
        cfg[k] = v

    for key in allowed_keys:
        if not cfg.get(key):
            emit({"ok": False, "error": f"Thiếu trường {key} trong {CONFIG_PATH}."}, 1)

    if not SAFE_USER_RE.match(cfg["USER"]):
        emit({"ok": False, "error": "USER không hợp lệ."}, 1)

    if not SAFE_NAME_RE.match(cfg["MAPPER_NAME"]):
        emit({"ok": False, "error": "MAPPER_NAME không hợp lệ."}, 1)

    validate_strict_path_syntax(cfg["IMAGE_PATH"], "IMAGE_PATH")
    validate_strict_path_syntax(cfg["MOUNT_POINT"], "MOUNT_POINT")

    try:
        pw = pwd.getpwnam(cfg["USER"])
    except KeyError:
        emit({"ok": False, "error": f"User không tồn tại: {cfg['USER']}"}, 1)

    if pw.pw_uid == 0:
        emit({"ok": False, "error": "USER không được là root."}, 1)

    # Verify Polkit caller UID when invoked via pkexec
    pkexec_uid = os.environ.get("PKEXEC_UID")
    if pkexec_uid is not None:
        try:
            caller_uid = int(pkexec_uid)
        except ValueError:
            emit({"ok": False, "error": "PKEXEC_UID không hợp lệ."}, 1)
        if caller_uid not in (0, pw.pw_uid):
            emit({"ok": False, "error": "User gọi helper không khớp với cấu hình được phép."}, 1)

    cfg["_UID"] = str(pw.pw_uid)
    cfg["_GID"] = str(pw.pw_gid)
    cfg["_HOME"] = pw.pw_dir
    return cfg


def get_mapper_state(mapper_name: str) -> dict:
    dev_path = Path(f"/dev/mapper/{mapper_name}")
    if not dev_path.exists():
        return {"open": False, "suspended": False}

    suspended = False
    try:
        dm = run_cmd(["dmsetup", "info", "-c", "--noheadings", "-o", "suspended", mapper_name], timeout=10)
        if dm.returncode == 0:
            out = dm.stdout.decode("utf-8", errors="replace").strip().lower()
            if out == "suspended":
                suspended = True
    except SystemExit:
        pass
    except Exception:
        pass

    if not suspended:
        cs = run_cmd(["cryptsetup", "status", mapper_name], timeout=10)
        cs_out = cs.stdout.decode("utf-8", errors="replace").lower()
        if "suspended" in cs_out:
            suspended = True

    return {"open": True, "suspended": suspended}


def get_mapper_mounts(mapper_name: str, mount_point: str) -> list[str]:
    targets: list[str] = []
    seen: set[str] = set()
    mapper_dev = f"/dev/mapper/{mapper_name}"
    dev_real = os.path.realpath(mapper_dev) if Path(mapper_dev).exists() else ""
    try:
        with open("/proc/mounts", "r", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 2:
                    continue
                src = unescape_proc_mount_field(parts[0])
                dst = unescape_proc_mount_field(parts[1])
                src_real = os.path.realpath(src) if src.startswith("/") else src
                if (
                    dst == mount_point
                    or src == mapper_dev
                    or (dev_real and src_real == dev_real)
                ):
                    if dst not in seen:
                        seen.add(dst)
                        targets.append(dst)
    except OSError:
        pass
    return targets


def is_mounted_with_mapper(mapper_name: str, mount_point: str) -> bool:
    mapper_dev = f"/dev/mapper/{mapper_name}"
    dev_real = os.path.realpath(mapper_dev) if Path(mapper_dev).exists() else ""
    try:
        with open("/proc/mounts", "r", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 2:
                    continue
                src = unescape_proc_mount_field(parts[0])
                dst = unescape_proc_mount_field(parts[1])
                src_real = os.path.realpath(src) if src.startswith("/") else src
                if dst == mount_point and (src == mapper_dev or (dev_real and src_real == dev_real)):
                    return True
    except OSError:
        pass
    return False


def get_fido2_info(image_path: str) -> dict:
    info = {
        "enrolled": False,
        "pin_required": False,
        "uv_required": False,
        "up_required": False,
    }
    try:
        st = os.lstat(image_path)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or (st.st_mode & 0o077) != 0:
            return info
    except OSError:
        return info

    proc = run_cmd(["cryptsetup", "luksDump", "--dump-json-metadata", image_path], timeout=15)
    if proc.returncode != 0:
        return info

    try:
        meta = json.loads(proc.stdout.decode("utf-8", errors="replace"))
        tokens = meta.get("tokens", {})
        fido_tokens = [t for t in tokens.values() if isinstance(t, dict) and t.get("type") == "systemd-fido2"]
        if not fido_tokens:
            return info
        info["enrolled"] = True
        info["pin_required"] = any(bool(t.get("fido2-clientPin-required", False)) for t in fido_tokens)
        info["uv_required"] = any(bool(t.get("fido2-uv-required", False)) for t in fido_tokens)
        info["up_required"] = any(bool(t.get("fido2-up-required", True)) for t in fido_tokens)
    except Exception:
        pass
    return info


def get_unencrypted_swaps() -> list[str]:
    unsafe: list[str] = []
    try:
        with open("/proc/swaps", "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
        for line in lines[1:]:
            parts = line.split()
            if not parts:
                continue
            dev = parts[0]
            # dm-crypt/LUKS devices appear as /dev/dm-* or /dev/mapper/*; zram is RAM-only
            if not (
                dev.startswith("/dev/dm-")
                or dev.startswith("/dev/mapper/")
                or dev.startswith("/dev/zram")
            ):
                unsafe.append(dev)
    except OSError:
        pass
    return unsafe


def get_status(cfg: dict) -> dict:
    img = cfg["IMAGE_PATH"]
    mapper = cfg["MAPPER_NAME"]
    mp = cfg["MOUNT_POINT"]

    img_exists = False
    try:
        st = os.lstat(img)
        img_exists = stat.S_ISREG(st.st_mode) and st.st_uid == 0 and (st.st_mode & 0o077) == 0
    except OSError:
        img_exists = False

    mstate = get_mapper_state(mapper)
    mounted = is_mounted_with_mapper(mapper, mp)
    fido2 = get_fido2_info(img) if img_exists else {
        "enrolled": False,
        "pin_required": False,
        "uv_required": False,
        "up_required": False,
    }

    return {
        "ok": True,
        "image_path": img,
        "mapper_name": mapper,
        "mount_point": mp,
        "image_exists": img_exists,
        "mapper_open": mstate["open"],
        "mapper_suspended": mstate["suspended"],
        "mounted": mounted,
        "fido2_enrolled": fido2["enrolled"],
        "fido2_pin_required": fido2["pin_required"],
        "fido2_uv_required": fido2["uv_required"],
        "fido2_up_required": fido2["up_required"],
        "unencrypted_swaps": get_unencrypted_swaps(),
    }


def ensure_root_dir_chain(dir_path: str, mode: int) -> None:
    """Create missing directories along a root-owned chain safely without following symlinks."""
    validate_root_owned_ancestors(dir_path, "DIRECTORY", check_target=True, allow_missing_tail=True)
    parts = dir_path.strip("/").split("/")
    current = ""
    for idx, part in enumerate(parts):
        current = f"{current}/{part}"
        if not os.path.lexists(current):
            target_mode = mode if idx == len(parts) - 1 else 0o711
            os.mkdir(current, target_mode)
            fd = os.open(current, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fchown(fd, 0, 0)
                os.fchmod(fd, target_mode)
            finally:
                os.close(fd)
        else:
            st = os.lstat(current)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                emit({"ok": False, "error": f"Đường dẫn không hợp lệ hoặc là symlink: {current}"}, 1)
            if st.st_uid != 0 or (st.st_mode & 0o022) != 0:
                emit({"ok": False, "error": f"Thư mục không thuộc root hoặc quyền ghi mở rộng: {current}"}, 1)


def prepare_unmounted_mountpoint(mount_point: str) -> None:
    """Ensure unmounted mount point exists and is locked down (root:root 0000)."""
    parent = os.path.dirname(mount_point)
    ensure_root_dir_chain(parent, 0o711)
    if not os.path.lexists(mount_point):
        os.mkdir(mount_point, 0o000)
    fd = os.open(mount_point, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if st.st_uid != 0 or (st.st_mode & 0o022) != 0:
            os.fchown(fd, 0, 0)
        os.fchmod(fd, 0o000)
    finally:
        os.close(fd)


def mount_mapper(mapper_name: str, mount_point: str) -> tuple[bool, str]:
    validate_root_owned_ancestors(mount_point, "MOUNT_POINT", check_target=False, allow_missing_tail=True)
    if is_mounted_with_mapper(mapper_name, mount_point):
        return True, ""

    # Refuse if something else is mounted on mount_point
    if get_mapper_mounts(mapper_name, mount_point):
        return False, f"Mount point {mount_point} đang bị chiếm bởi mount khác."

    prepare_unmounted_mountpoint(mount_point)
    dev = f"/dev/mapper/{mapper_name}"
    proc = run_cmd(
        [
            "mount",
            "-o",
            "nodev,nosuid,noexec,noatime",
            dev,
            mount_point,
        ],
        timeout=20,
    )
    if proc.returncode != 0:
        return False, proc.stderr.decode("utf-8", errors="replace").strip() or "Lỗi mount."
    return True, ""


def drop_caches() -> None:
    try:
        run_cmd(["sync"], timeout=15)
        Path("/proc/sys/vm/drop_caches").write_text("3\n", encoding="utf-8")
    except OSError:
        pass


def detach_image_loop_devices(image_path: str) -> None:
    """Detach ONLY loop devices associated with image_path (never global losetup -D)."""
    real_img = os.path.realpath(image_path)
    try:
        proc = run_cmd(["losetup", "-j", real_img, "-O", "NAME", "--noheadings"], timeout=10)
    except SystemExit:
        return
    except Exception:
        return
    if proc.returncode != 0:
        return
    for raw in proc.stdout.decode("utf-8", errors="replace").splitlines():
        dev = raw.strip()
        if SAFE_LOOP_RE.match(dev):
            try:
                run_cmd(["losetup", "-d", dev], timeout=10)
            except Exception:
                pass


def get_ancestor_pids() -> set[int]:
    ancestors: set[int] = {1, os.getpid()}
    pid = os.getppid()
    for _ in range(32):
        if pid <= 1 or pid in ancestors:
            break
        ancestors.add(pid)
        try:
            with open(f"/proc/{pid}/stat", "r", encoding="utf-8") as f:
                stat_txt = f.read()
            rparen = stat_txt.rfind(")")
            if rparen == -1:
                break
            fields = stat_txt[rparen + 2 :].split()
            pid = int(fields[1])
        except Exception:
            break
    return ancestors


def get_proc_uids(pid: int) -> tuple[int, int] | None:
    try:
        with open(f"/proc/{pid}/status", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("Uid:"):
                    parts = line.split()
                    if len(parts) >= 3:
                        return int(parts[1]), int(parts[2])
    except OSError:
        return None
    return None


def path_inside_mount(candidate: str, mount_point: str) -> bool:
    if candidate == mount_point:
        return True
    prefix = mount_point + "/"
    return candidate.startswith(prefix)


def find_mount_holders(mount_point: str, target_uid: int) -> list[int]:
    """Identify processes owned by target_uid holding cwd, root, fds, or mmap files inside mount_point."""
    holders: list[int] = []
    protected = get_ancestor_pids()
    try:
        entries = os.listdir("/proc")
    except OSError:
        return holders

    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid in protected:
            continue
        uids = get_proc_uids(pid)
        if uids is None or (uids[0] != target_uid and uids[1] != target_uid):
            continue

        matched = False
        for link_name in ("cwd", "root"):
            try:
                target = os.readlink(f"/proc/{pid}/{link_name}")
                if path_inside_mount(target, mount_point):
                    matched = True
                    break
            except OSError:
                pass

        if not matched:
            fd_dir = f"/proc/{pid}/fd"
            try:
                for fd_name in os.listdir(fd_dir):
                    try:
                        target = os.readlink(f"{fd_dir}/{fd_name}")
                        if target.endswith(" (deleted)"):
                            target = target[: -len(" (deleted)")]
                        if path_inside_mount(target, mount_point):
                            matched = True
                            break
                    except OSError:
                        continue
            except OSError:
                pass

        if not matched:
            try:
                with open(f"/proc/{pid}/maps", "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        parts = line.split(None, 5)
                        if len(parts) == 6:
                            mapped = parts[5].strip()
                            if mapped.endswith(" (deleted)"):
                                mapped = mapped[: -len(" (deleted)")]
                            if path_inside_mount(mapped, mount_point):
                                matched = True
                                break
            except OSError:
                pass

        if matched:
            holders.append(pid)

    return sorted(holders)


def terminate_mount_holders(mount_point: str, target_uid: int) -> None:
    pids = find_mount_holders(mount_point, target_uid)
    if not pids:
        return

    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass

    deadline = time.monotonic() + 1.2
    while time.monotonic() < deadline:
        remaining = find_mount_holders(mount_point, target_uid)
        if not remaining:
            return
        time.sleep(0.15)

    remaining = find_mount_holders(mount_point, target_uid)
    for pid in remaining:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    if remaining:
        time.sleep(0.35)


def cmd_status(cfg: dict) -> None:
    emit(get_status(cfg))


def cmd_unlock(cfg: dict, method: str) -> None:
    img = cfg["IMAGE_PATH"]
    mapper = cfg["MAPPER_NAME"]
    mp = cfg["MOUNT_POINT"]

    validate_existing_image(img)
    validate_root_owned_ancestors(mp, "MOUNT_POINT", check_target=False, allow_missing_tail=True)

    mstate = get_mapper_state(mapper)
    if mstate["open"] and not mstate["suspended"]:
        if is_mounted_with_mapper(mapper, mp):
            st = get_status(cfg)
            st["message"] = "LUKS2 đã đang mở."
            emit(st)
        # Anomalous state (mapper open but unmounted): close first so auth is never bypassed
        close_proc = run_cmd(["cryptsetup", "close", mapper], timeout=15)
        if close_proc.returncode != 0:
            emit(
                {
                    "ok": False,
                    "error": "Mapper đang mở ở trạng thái bất thường và không thể đóng để xác thực lại.",
                },
                1,
            )
        mstate = {"open": False, "suspended": False}

    resuming = mstate["open"] and mstate["suspended"]

    if method == "fido2":
        fido2_info = get_fido2_info(img)
        if not fido2_info["enrolled"]:
            emit({"ok": False, "error": "a.img chưa được đăng ký khóa FIDO2. Hãy đăng ký FIDO2 trước."}, 1)

        if resuming:
            cs_cmd = ["cryptsetup", "luksResume", "--disable-keyring", "--token-only", mapper]
        else:
            cs_cmd = ["cryptsetup", "open", "--type", "luks2", "--disable-keyring", "--token-only", img, mapper]

        if fido2_info["pin_required"]:
            pin_buf = bytearray(sys.stdin.buffer.read(1024))
            try:
                while pin_buf and pin_buf[-1] in (10, 13):
                    pin_buf.pop()
                if not pin_buf:
                    emit({"ok": False, "error": "Khóa FIDO2 yêu cầu mã PIN nhưng chưa nhập PIN."}, 1)
                rc, err_out = run_cryptsetup_with_pty_pin(cs_cmd, pin_buf, timeout=75)
            finally:
                zeroize_bytearray(pin_buf)
            if rc != 0:
                emit({"ok": False, "error": err_out or "Không thể mở khóa LUKS2 bằng FIDO2 + PIN."}, 1)
        else:
            proc = run_cmd(cs_cmd, timeout=75)
            if proc.returncode != 0:
                err = proc.stderr.decode("utf-8", errors="replace").strip()
                emit({"ok": False, "error": err or "Không thể mở khóa LUKS2 bằng FIDO2."}, 1)

    elif method == "passphrase":
        pw_buf = bytearray(sys.stdin.buffer.read(4096))
        try:
            while pw_buf and pw_buf[-1] in (10, 13):
                pw_buf.pop()
            if not pw_buf:
                emit({"ok": False, "error": "Mật khẩu trống."}, 1)
            if resuming:
                cs_cmd = ["cryptsetup", "luksResume", "--disable-keyring", "--key-file=-", mapper]
            else:
                cs_cmd = ["cryptsetup", "open", "--type", "luks2", "--disable-keyring", "--key-file=-", img, mapper]
            proc = run_cmd(cs_cmd, input_bytes=bytes(pw_buf), timeout=45)
        finally:
            zeroize_bytearray(pw_buf)
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            emit({"ok": False, "error": err or "Sai mật khẩu hoặc không thể mở khóa LUKS2."}, 1)
    else:
        emit({"ok": False, "error": f"Phương thức mở khóa không hợp lệ: {method}"}, 1)

    ok, err = mount_mapper(mapper, mp)
    if not ok:
        # Never leave dm-crypt volume key sitting in RAM if mount failed
        c_proc = run_cmd(["cryptsetup", "close", mapper], timeout=15)
        if c_proc.returncode != 0:
            run_cmd(["cryptsetup", "luksSuspend", mapper], timeout=15)
        detach_image_loop_devices(img)
        drop_caches()
        emit({"ok": False, "error": err}, 1)

    status = get_status(cfg)
    status["message"] = "Đã mở khóa LUKS2 thành công."
    emit(status)


def cmd_lock(cfg: dict, force_kill: bool = False) -> None:
    img = cfg["IMAGE_PATH"]
    mapper = cfg["MAPPER_NAME"]
    mp = cfg["MOUNT_POINT"]
    uid = int(cfg["_UID"])
    errors: list[str] = []
    suspended_failsafe = False

    validate_root_owned_ancestors(mp, "MOUNT_POINT", check_target=False, allow_missing_tail=True)

    run_cmd(["sync"], timeout=15)

    for target_mp in get_mapper_mounts(mapper, mp):
        unmounted = False
        for _ in range(4):
            proc = run_cmd(["umount", target_mp], timeout=15)
            if proc.returncode == 0:
                unmounted = True
                break
            time.sleep(0.2)

        if not unmounted and force_kill:
            terminate_mount_holders(target_mp, uid)
            for _ in range(4):
                proc = run_cmd(["umount", target_mp], timeout=15)
                if proc.returncode == 0:
                    unmounted = True
                    break
                time.sleep(0.2)

        if not unmounted:
            holders = find_mount_holders(target_mp, uid)
            msg = f"Không thể unmount {target_mp} vì có tiến trình đang giữ file"
            if holders:
                msg += f" (PID: {', '.join(str(p) for p in holders)})"
            errors.append(msg)

    # Lock down unmounted mount point directory (root:root 0000)
    if not get_mapper_mounts(mapper, mp) and os.path.lexists(mp):
        try:
            prepare_unmounted_mountpoint(mp)
        except Exception:
            pass

    mstate = get_mapper_state(mapper)
    if mstate["open"]:
        closed = False
        for _ in range(4):
            proc = run_cmd(["cryptsetup", "close", mapper], timeout=15)
            if proc.returncode == 0:
                closed = True
                break
            time.sleep(0.25)

        if not closed:
            # Anti-cold-boot failsafe: wipe the master key from dm-crypt RAM immediately
            susp = run_cmd(["cryptsetup", "luksSuspend", mapper], timeout=15)
            if susp.returncode == 0:
                suspended_failsafe = True
                errors.append(
                    "Không thể đóng hẳn mapper nhưng đã kích hoạt luksSuspend để xóa khóa khỏi RAM chống Cold Boot."
                )
            else:
                err = proc.stderr.decode("utf-8", errors="replace").strip()
                errors.append(err or "Không thể đóng hoặc suspend cryptsetup mapper.")

    # Detach ONLY loop device(s) backing our specific image
    if os.path.lexists(img):
        detach_image_loop_devices(img)
    drop_caches()

    status = get_status(cfg)
    if errors or status["mapper_open"] or status["mounted"]:
        status["ok"] = False
        status["error"] = "; ".join(errors) if errors else "Container vẫn chưa đóng hoàn toàn."
        emit(status, 1)

    status["message"] = "Đã đóng hẳn LUKS2, gỡ loop device của vault, xóa khóa khỏi RAM và xóa page cache."
    emit(status)


def cmd_init(cfg: dict, size_mb: int) -> None:
    img = cfg["IMAGE_PATH"]
    mapper = cfg["MAPPER_NAME"]
    mp = cfg["MOUNT_POINT"]
    uid = int(cfg["_UID"])
    gid = int(cfg["_GID"])

    if size_mb < 32 or size_mb > 4096:
        emit({"ok": False, "error": "Kích thước hợp lệ: từ 32 MB đến 4096 MB."}, 1)

    validate_root_owned_ancestors(img, "IMAGE_PATH", check_target=False, allow_missing_tail=True)
    validate_root_owned_ancestors(mp, "MOUNT_POINT", check_target=False, allow_missing_tail=True)

    if os.path.lexists(img):
        emit({"ok": False, "error": f"File đã tồn tại: {img}. Hãy di chuyển hoặc xóa thủ công nếu muốn tạo lại."}, 1)

    pw_buf = bytearray(sys.stdin.buffer.read(4096))
    img_created = False
    mapper_opened = False
    mounted_now = False
    err_msg: str | None = None

    try:
        while pw_buf and pw_buf[-1] in (10, 13):
            pw_buf.pop()
        if len(pw_buf) < 12:
            err_msg = "Mật khẩu khôi phục phải có ít nhất 12 ký tự."
        else:
            img_parent = os.path.dirname(img)
            ensure_root_dir_chain(img_parent, 0o700)

            # Atomically create image file (no overwrite, no symlink following) owned by root:root 0600
            fd = os.open(img, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            img_created = True
            try:
                os.fchown(fd, 0, 0)
                os.fchmod(fd, 0o600)
                # Pre-fill with CSPRNG bytes to hide ciphertext allocation patterns on disk
                chunk_size = 1024 * 1024
                for _ in range(size_mb):
                    os.write(fd, os.urandom(chunk_size))
                os.fsync(fd)
            finally:
                os.close(fd)

            fmt = run_cmd(
                [
                    "cryptsetup",
                    "luksFormat",
                    "--type",
                    "luks2",
                    "--cipher",
                    "aes-xts-plain64",
                    "--key-size",
                    "512",
                    "--hash",
                    "sha512",
                    "--sector-size",
                    "4096",
                    "--pbkdf",
                    "argon2id",
                    "--iter-time",
                    "5000",
                    "--pbkdf-memory",
                    "1048576",
                    "--pbkdf-parallel",
                    "4",
                    "--batch-mode",
                    "--key-file=-",
                    img,
                ],
                input_bytes=bytes(pw_buf),
                timeout=90,
            )
            if fmt.returncode != 0:
                err_msg = fmt.stderr.decode("utf-8", errors="replace").strip() or "Lỗi luksFormat."
            else:
                op = run_cmd(
                    [
                        "cryptsetup",
                        "open",
                        "--type",
                        "luks2",
                        "--disable-keyring",
                        "--key-file=-",
                        img,
                        mapper,
                    ],
                    input_bytes=bytes(pw_buf),
                    timeout=45,
                )
                if op.returncode != 0:
                    err_msg = op.stderr.decode("utf-8", errors="replace").strip() or "Lỗi mở LUKS2 sau khi tạo."
                else:
                    mapper_opened = True
                    dev = f"/dev/mapper/{mapper}"
                    mk = run_cmd(["mkfs.ext4", "-F", "-q", "-L", "KPXC_KEYVAULT", dev], timeout=45)
                    if mk.returncode != 0:
                        err_msg = mk.stderr.decode("utf-8", errors="replace").strip() or "Lỗi mkfs.ext4."
                    else:
                        ok, m_err = mount_mapper(mapper, mp)
                        if not ok:
                            err_msg = m_err
                        else:
                            mounted_now = True
                            # Set ownership/permissions ONLY on the verified mounted ext4 root fd
                            mfd = os.open(mp, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                            try:
                                os.fchown(mfd, uid, gid)
                                os.fchmod(mfd, 0o700)
                            finally:
                                os.close(mfd)
                            run_cmd(["sync"], timeout=15)
    except Exception as exc:
        err_msg = f"Lỗi khi khởi tạo vault: {exc}"
    finally:
        zeroize_bytearray(pw_buf)
        if err_msg is not None:
            if mounted_now:
                run_cmd(["umount", mp], timeout=15)
            if mapper_opened:
                c_proc = run_cmd(["cryptsetup", "close", mapper], timeout=15)
                if c_proc.returncode != 0:
                    run_cmd(["cryptsetup", "luksSuspend", mapper], timeout=15)
            if img_created:
                detach_image_loop_devices(img)
                try:
                    os.unlink(img)
                except OSError:
                    pass
            drop_caches()

    if err_msg is not None:
        emit({"ok": False, "error": err_msg}, 1)

    status = get_status(cfg)
    status["message"] = "Đã tạo a.img (LUKS2) an toàn! Hãy dùng KeePassXC lưu keyfile vào thư mục mount rồi đóng vault."
    emit(status)


def cmd_enroll_fido2(
    cfg: dict,
    device: str,
    client_pin: str,
    uv: str,
    wipe_old: str,
) -> None:
    """Interactive FIDO2 enrollment invoked inside a terminal via pkexec (requires admin auth)."""
    img = cfg["IMAGE_PATH"]
    validate_existing_image(img)

    if not SAFE_FIDO2_DEV_RE.match(device):
        print(f"Lỗi: Thiết bị FIDO2 không hợp lệ: {device}", file=sys.stderr)
        sys.exit(1)

    cryptenroll = resolve_bin("systemd-cryptenroll")

    print("=== Thiết bị FIDO2 hiện có ===", flush=True)
    subprocess.run([cryptenroll, "--fido2-device=list"], env=SAFE_ENV)
    print(flush=True)

    if wipe_old == "yes":
        print(f"=== Xóa slot FIDO2 cũ trên {img} ===", flush=True)
        subprocess.run([cryptenroll, "--wipe-slot=fido2", img], env=SAFE_ENV)
        print(flush=True)

    print(f"=== Đăng ký khóa FIDO2 vào {img} ===", flush=True)
    print(f"  Thiết bị : {device}", flush=True)
    print(f"  PIN      : {client_pin}", flush=True)
    print(f"  UV       : {uv}", flush=True)
    print("  UP       : yes", flush=True)
    if client_pin != "yes":
        print(
            "  [CẢNH BÁO BẢO MẬT] Đang tắt PIN FIDO2 — ai cầm khóa đều có thể chạm để mở!",
            flush=True,
        )
    print("Nhập mật khẩu khôi phục LUKS2, sau đó chạm khóa FIDO2 khi đèn nhấp nháy...", flush=True)
    print(flush=True)

    proc = subprocess.run(
        [
            cryptenroll,
            f"--fido2-device={device}",
            f"--fido2-with-client-pin={client_pin}",
            f"--fido2-with-user-verification={uv}",
            "--fido2-with-user-presence=yes",
            img,
        ],
        env=SAFE_ENV,
    )
    drop_caches()
    if proc.returncode != 0:
        print("\nĐăng ký khóa FIDO2 thất bại.", file=sys.stderr)
        sys.exit(proc.returncode)
    print("\nĐã đăng ký khóa FIDO2 thành công!")
    sys.exit(0)


def main() -> None:
    harden_process()

    parser = argparse.ArgumentParser(description="LUKS KeyVault hardened privileged helper")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status")

    p_unlock = sub.add_parser("unlock")
    p_unlock.add_argument("--method", choices=["fido2", "passphrase"], default="fido2")

    p_lock = sub.add_parser("lock")
    p_lock.add_argument("--force-kill", action="store_true")

    p_init = sub.add_parser("init")
    p_init.add_argument("--size-mb", type=int, default=32)

    p_enroll = sub.add_parser("enroll-fido2")
    p_enroll.add_argument("--device", default="auto")
    p_enroll.add_argument("--client-pin", choices=["yes", "no"], default="yes")
    p_enroll.add_argument("--uv", choices=["yes", "no"], default="no")
    p_enroll.add_argument("--wipe-old", choices=["yes", "no"], default="no")

    args = parser.parse_args()
    ensure_root()
    cfg = load_config()
    lock_fd = acquire_lockfile()
    try:
        if args.command == "status":
            cmd_status(cfg)
        elif args.command == "unlock":
            cmd_unlock(cfg, args.method)
        elif args.command == "lock":
            cmd_lock(cfg, args.force_kill)
        elif args.command == "init":
            cmd_init(cfg, args.size_mb)
        elif args.command == "enroll-fido2":
            cmd_enroll_fido2(cfg, args.device, args.client_pin, args.uv, args.wipe_old)
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
        except OSError:
            pass


if __name__ == "__main__":
    main()
