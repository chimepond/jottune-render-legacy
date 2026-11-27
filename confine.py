# Copyright (c) 2026 Nenad Micic
# SPDX-License-Identifier: Apache-2.0

"""Start each pipeline stage with only the files and sockets its role needs.

macOS uses sandbox-exec with a deny-by-default profile. Linux uses the
build/jottune-confine launcher: no_new_privs, Landlock and a seccomp filter.
A confined stage cannot start other programs, write outside the folders it
was given, read a home directory or open a socket to a port it was not given.
"""

import os
from pathlib import Path
import subprocess
import sys


MODES = ("off", "best-effort", "require")
ROOT = Path(__file__).resolve().parent
LAUNCHER = ROOT / "build" / "jottune-confine"
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
FILE_ABI = 3  # the first Landlock ABI that controls truncation (Linux 6.2)
TCP_ABI = 4  # the first Landlock ABI with TCP port rules (Linux 6.7)

# Shared libraries and trust stores. No home directory and no service data.
SYSTEM = {
    "darwin": (
        "/usr/lib", "/usr/share", "/System/Library", "/Library/Apple", "/private/etc/ssl",
        "/opt/homebrew/Cellar", "/opt/homebrew/opt", "/opt/homebrew/lib",
        "/opt/homebrew/etc/openssl@3", "/opt/homebrew/etc/ca-certificates",
        "/opt/homebrew/etc/gnutls",
        "/usr/local/Cellar", "/usr/local/opt", "/usr/local/lib", "/usr/local/etc/openssl@3",
        "/usr/local/etc/ca-certificates", "/usr/local/etc/gnutls",
        "/opt/local/lib", "/opt/local/libexec", "/opt/local/etc/openssl",
        "/opt/local/share/curl", "/nix/store", "/dev/urandom", "/dev/random",
    ),
    "linux": (
        "/usr", "/lib", "/lib32", "/lib64", "/libx32", "/nix/store",
        "/etc/ld.so.cache", "/etc/ld.so.conf", "/etc/ld.so.conf.d", "/etc/ld-musl-x86_64.path",
        "/etc/ld-musl-aarch64.path", "/etc/ssl", "/etc/pki", "/etc/ca-certificates",
        "/etc/gnutls", "/etc/crypto-policies",
        "/sys/devices/system/cpu", "/proc/cpuinfo", "/dev/urandom", "/dev/random",
    ),
}
# Variables a stage may inherit: where its libraries and trust anchors are.
LIBRARY_PATHS = ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "DYLD_FALLBACK_LIBRARY_PATH",
                 "SSL_CERT_FILE", "SSL_CERT_DIR")
ENVIRONMENT = LIBRARY_PATHS + ("TERM", "NO_COLOR", "AV_LOG_FORCE_NOCOLOR", "SYSTEMROOT")


def platform():
    return "linux" if sys.platform.startswith("linux") else sys.platform


DEFAULT = "require" if platform() in SYSTEM else "best-effort"


def environment():
    """The stages get no tokens, proxies or FFmpeg switches from the caller."""
    return {name: os.environ[name] for name in ENVIRONMENT if name in os.environ}


def own_files(program):
    """A binary and the library folders installed beside its bin folder."""
    binary = Path(program).resolve()
    if binary.parent.name != "bin":
        return [binary]
    return [binary, binary.parent.parent / "lib", binary.parent.parent / "lib64"]


def readable(program, extra):
    paths = [Path(path) for path in SYSTEM.get(platform(), ())]
    for name in LIBRARY_PATHS:
        paths += [Path(item) for item in os.environ.get(name, "").split(os.pathsep) if item]
    paths += [*own_files(program), *map(Path, extra)]
    found = []
    for path in paths:
        if path.is_absolute() and path.exists():
            path = path.resolve()
            if path not in found:
                found.append(path)
    return found


def quoted(path):
    return '"' + str(path).replace("\\", "\\\\").replace('"', '\\"') + '"'


def seatbelt_profile(program, read, write, connect):
    rules = [
        "(version 1)", "(deny default)", '(import "system.sb")',
        # The imported baseline opens the system log's socket to every process.
        "(deny network-outbound (remote unix-socket))",
        f"(allow process-exec (literal {quoted(program)}))",
        "(allow signal (target self))",
        '(allow file-read* file-write-data (literal "/dev/null"))',
    ]
    ancestors = []
    for path in [*read, *write]:
        kind = "subpath" if path.is_dir() else "literal"
        rules.append(f"(allow file-read* ({kind} {quoted(path)}))")
        ancestors += [parent for parent in path.parents if parent not in ancestors]
    for path in write:
        # Regular files only: no link for the parent to follow out of the folder.
        rules.append(f"(allow file-write-data (subpath {quoted(path)}))")
        rules.append("(allow file-write-create (require-all (vnode-type REGULAR-FILE) "
                     f"(subpath {quoted(path)})))")
    # Path lookup needs the names above an allowed file, not their contents.
    for path in ancestors:
        rules.append(f"(allow file-read-metadata (literal {quoted(path)}))")
    for port in connect:
        rules.append(f'(allow network-outbound (remote tcp "localhost:{int(port)}"))')
    return "\n".join(rules)


def detect():
    """Return (backend, Landlock ABI, why confinement is unavailable)."""
    try:
        if platform() == "darwin":
            probe = [SANDBOX_EXEC, "-p", "(version 1)(allow default)", "/usr/bin/true"]
            if subprocess.run(probe, capture_output=True, timeout=10).returncode == 0:
                return "seatbelt", 0, ""
            return None, 0, "sandbox-exec cannot apply a profile in this session"
        if platform() == "linux":
            if not os.access(LAUNCHER, os.X_OK):
                return None, 0, f"build the launcher with make -C {ROOT}"
            probe = subprocess.run([str(LAUNCHER), "--probe"], capture_output=True,
                                   text=True, timeout=10)
            state = dict(item.split("=") for item in probe.stdout.split())
            abi = int(state.get("landlock", 0))
            if abi < 1 or state.get("seccomp") != "1":
                return None, abi, "this kernel offers no Landlock (Linux 5.13) or no seccomp filter"
            return "landlock", abi, ""
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        return None, 0, f"confinement probe failed: {error}"
    return None, 0, f"no confinement backend for {sys.platform}"


class Confinement:
    """Wrap a stage's command line for the platform's sandbox."""

    def __init__(self, mode):
        self.mode = mode
        self.reported = set()
        self.backend, self.abi, reason = (None, 0, "") if mode == "off" else detect()
        if reason:
            self.unavailable(reason)
        elif self.backend == "landlock" and self.abi < FILE_ABI:
            self.unavailable(f"Landlock ABI {self.abi} cannot stop a stage from emptying "
                             "the files it may read (needs Linux 6.2)")

    def unavailable(self, reason):
        if self.mode == "require":
            raise RuntimeError(
                f"confinement is required but unavailable: {reason}\n"
                "use --confine best-effort to run with what this system offers, "
                "or --confine off for input you trust"
            )
        if reason not in self.reported:
            self.reported.add(reason)
            print(f"jottune-render: warning: running with less confinement: {reason}",
                  file=sys.stderr)

    def wrap(self, command, read=(), write=(), connect=()):
        """Return command confined to reading read, writing write and TCP ports connect."""
        if not self.backend:
            return list(command)
        if connect and self.backend == "landlock" and self.abi < TCP_ABI:
            self.unavailable(f"Landlock ABI {self.abi} cannot limit TCP ports (needs Linux 6.7)")
        program = Path(command[0]).resolve()
        write = [Path(path).resolve() for path in write]
        read = readable(program, read)
        if self.backend == "seatbelt":
            profile = seatbelt_profile(program, read, write, connect)
            return [SANDBOX_EXEC, "-p", profile, str(program), *command[1:]]
        wrapped = [str(LAUNCHER)]
        if self.mode != "require":
            wrapped.append("--partial")
        for option, values in (("--read", read), ("--write", write), ("--connect", connect)):
            for value in values:
                wrapped += [option, str(value)]
        return wrapped + ["--", str(program), *command[1:]]
