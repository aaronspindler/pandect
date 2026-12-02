"""Linux filesystem and syscall confinement for the child parser process."""

import ctypes
import errno
import os
import platform
import struct
import sys
from pathlib import Path

LANDLOCK_CREATE_RULESET = 444
LANDLOCK_ADD_RULE = 445
LANDLOCK_RESTRICT_SELF = 446
LANDLOCK_CREATE_RULESET_VERSION = 1
LANDLOCK_RULE_PATH_BENEATH = 1
PR_SET_NO_NEW_PRIVS = 38

EXECUTE, WRITE_FILE, READ_FILE, READ_DIR = (1 << bit for bit in range(4))
REMOVE_DIR = 1 << 4
REMOVE_FILE = 1 << 5
MAKE_DIR = 1 << 7
MAKE_REG = 1 << 8
TRUNCATE = 1 << 14
IOCTL_DEV = 1 << 15

# Default-allow seccomp keeps ordinary file decoders and native runtimes usable.
# Deny communication and cross-process memory operations in the child tree.
DENIED_SYSCALLS = (
    "socket",
    "socketpair",
    "io_uring_setup",
    "ptrace",
    "process_vm_readv",
    "process_vm_writev",
    "process_madvise",
    "pidfd_getfd",
    "pidfd_send_signal",
    "kill",
    "tkill",
    "tgkill",
    "rt_sigqueueinfo",
    "rt_tgsigqueueinfo",
    "perf_event_open",
    "bpf",
    "setns",
    "unshare",
)


def _checked(result):
    if result < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return result


def _landlock(libc, project, parser_package, scratch):
    abi = _checked(
        libc.syscall(LANDLOCK_CREATE_RULESET, None, 0, LANDLOCK_CREATE_RULESET_VERSION)
    )
    if abi < 3:
        raise OSError("Landlock ABI 3 or later is required.")
    handled = (1 << 15) - 1
    if abi >= 5:
        handled |= IOCTL_DEV
    attr = ctypes.c_uint64(handled)
    ruleset = _checked(
        libc.syscall(
            LANDLOCK_CREATE_RULESET, ctypes.byref(attr), ctypes.sizeof(attr), 0
        )
    )
    try:
        readonly = READ_FILE | READ_DIR | EXECUTE
        writable = (
            READ_FILE
            | READ_DIR
            | WRITE_FILE
            | REMOVE_DIR
            | REMOVE_FILE
            | MAKE_DIR
            | MAKE_REG
            | TRUNCATE
        )
        paths = {
            Path("/usr"): readonly,
            Path("/lib"): readonly,
            Path("/lib64"): readonly,
            Path("/etc/fonts"): READ_FILE | READ_DIR,
            Path("/etc/ld.so.cache"): READ_FILE,
            Path(sys.prefix): readonly,
            project / "core": readonly,
            project / parser_package: readonly,
            scratch: writable,
        }
        for path, access in paths.items():
            if not path.exists():
                continue
            fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            try:
                rule = struct.pack("=Qi", access, fd)
                _checked(
                    libc.syscall(
                        LANDLOCK_ADD_RULE, ruleset, LANDLOCK_RULE_PATH_BENEATH, rule, 0
                    )
                )
            finally:
                os.close(fd)
        _checked(libc.syscall(LANDLOCK_RESTRICT_SELF, ruleset, 0))
    finally:
        os.close(ruleset)


def _deny_syscalls(seccomp):
    seccomp.seccomp_init.argtypes = [ctypes.c_uint32]
    seccomp.seccomp_init.restype = ctypes.c_void_p
    seccomp.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    seccomp.seccomp_rule_add.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_int,
        ctypes.c_uint,
    ]
    seccomp.seccomp_load.argtypes = [ctypes.c_void_p]
    seccomp.seccomp_release.argtypes = [ctypes.c_void_p]
    context = seccomp.seccomp_init(0x7FFF0000)  # SCMP_ACT_ALLOW
    if not context:
        raise OSError("Could not initialize seccomp.")
    try:
        deny = 0x00050000 | errno.EPERM  # SCMP_ACT_ERRNO(EPERM)
        for name in DENIED_SYSCALLS:
            number = seccomp.seccomp_syscall_resolve_name(name.encode("ascii"))
            if number >= 0 and seccomp.seccomp_rule_add(context, deny, number, 0) != 0:
                raise OSError("Could not configure the parser seccomp policy.")
        if seccomp.seccomp_load(context) != 0:
            raise OSError("Could not load the parser seccomp policy.")
    finally:
        seccomp.seccomp_release(context)


def restrict_parser(project, parser_package, scratch):
    """Apply both policies before importing native parsers or accessing input."""
    if sys.platform != "linux" or platform.machine() not in {"x86_64", "aarch64"}:
        raise OSError("Parser confinement requires Linux AMD64 or ARM64.")
    libc = ctypes.CDLL("libc.so.6", use_errno=True)
    seccomp = ctypes.CDLL("libseccomp.so.2")
    _checked(libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0))
    _landlock(libc, project, parser_package, scratch)
    _deny_syscalls(seccomp)
