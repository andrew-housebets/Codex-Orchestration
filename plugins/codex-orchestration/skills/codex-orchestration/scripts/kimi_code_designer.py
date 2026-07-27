"""Sealed, tool-free Kimi Code CLI bridge for one Kimi K3 design handoff."""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import io
import json
import math
import os
import select
import signal
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import fcntl
except ModuleNotFoundError:  # pragma: no cover - exercised by hosted Windows CI
    fcntl = None  # type: ignore[assignment]

KIMI_PROVIDER = "managed:kimi-code"
KIMI_PROTOCOL = "openai"
KIMI_TRACE_PROVIDER = "kimi"
KIMI_MODEL = "k3"
KIMI_MODEL_ALIAS = "kimi-code/k3"
KIMI_EFFORT = "max"
KIMI_CLI_VERSION = "0.29.2"
MAX_EXECUTABLE_BYTES = 256 * 1024 * 1024
MAX_PACKET_BYTES = 128 * 1024
MAX_STDOUT_BYTES = 2 * 1024 * 1024
MAX_STDERR_BYTES = 256 * 1024
MAX_WIRE_BYTES = 4 * 1024 * 1024
MAX_CREDENTIAL_BYTES = 128 * 1024
MAX_SESSION_ENTRIES = 4096
MAX_STREAM_EVENTS = 3
MAX_WIRE_RECORDS = 256
KIMI_TIMEOUT_SECONDS = 300
PROBE_TIMEOUT_SECONDS = 15
PACKET_READ_TIMEOUT_SECONDS = 15
PROCESS_CLEANUP_SECONDS = 2
PIPE_JOIN_SECONDS = 2
_PIPE_CHUNK_BYTES = 64 * 1024
_RENAME_EXCHANGE = 2
_PR_SET_PDEATHSIG = 1
_TMPFS_MAGIC = 0x01021994
_VOLATILE_TEMP_PREFIX = "codex-kimi-designer-"
_TEMP_MARKER = ".codex-orchestration-kimi"
_TEMP_MARKER_BYTES = b"codex-orchestration:kimi-code-designer:1\n"
_REQUIRED_HELP_CONTROLS = (
    "--model <model>",
    "--prompt <prompt>",
    "--output-format <format>",
    "--skills-dir <dir>",
    "--agent-file <path>",
)
_SEALED_CONFIG = """default_model = "kimi-code/k3"

[providers."managed:kimi-code"]
type = "kimi"
api_key = ""
base_url = "https://api.kimi.com/coding/v1"

[providers."managed:kimi-code".oauth]
storage = "file"
key = "oauth/kimi-code"

[models."kimi-code/k3"]
provider = "managed:kimi-code"
model = "k3"
max_context_size = 1048576
capabilities = ["thinking", "always_thinking", "image_in", "video_in", "tool_use"]
display_name = "K3"
support_efforts = ["low", "high", "max"]
default_effort = "high"
"""
_REQUEST_REQUIRED_KEYS = frozenset(
    {
        "type",
        "kind",
        "provider",
        "model",
        "modelAlias",
        "thinkingEffort",
        "maxTokens",
        "toolSelect",
        "systemPromptHash",
        "toolsHash",
        "messageCount",
        "turnStep",
        "time",
    }
)
_REQUEST_OPTIONAL_KEYS = frozenset(
    {
        "thinkingKeep",
        "temperature",
        "topP",
        "betaApi",
        "systemPrompt",
        "projection",
    }
)
_ALLOWED_LIFECYCLE_RECORD_TYPES = frozenset(
    {
        "metadata",
        "config.update",
        "turn.prompt",
        "context.append_message",
        "context.append_loop_event",
        "context.update_token_count",
        "usage.record",
        "tools.set_active_tools",
        "permission.set_mode",
    }
)
_OAUTH_KEYS = frozenset(
    {
        "access_token",
        "refresh_token",
        "expires_at",
        "scope",
        "token_type",
        "expires_in",
    }
)
_AGENT_FILE = """---
name: codex-orchestration-kimi-designer
description: Produce one bounded design handoff for the Codex root.
tools: []
---

You are the Designer in a root-directed Codex workflow. Produce only the design
handoff requested in the packet. Do not edit implementation code, invoke tools,
direct other roles, spawn descendants, or claim that you performed actions.
Return a concrete, implementation-ready design specification in plain text.
"""


class KimiDesignerError(RuntimeError):
    """The sealed Kimi Designer route is unavailable or failed validation."""


@dataclass(frozen=True)
class _SourceState:
    credentials_dir: tuple[int, int]


@dataclass(frozen=True)
class _Executable:
    source: Path
    descriptor: int
    launch_path: str
    digest: str
    source_identity: tuple[int, int, int, int]


@dataclass
class _Credential:
    source: Path
    source_descriptor: int
    descriptor: int
    projected_path: str
    source_identity: tuple[int, int, int, int]
    source_digest: str
    directory_identity: tuple[int, int]
    writable: bool
    committed_identity: tuple[int, int, int, int] | None = None


@dataclass(frozen=True)
class _SealedInput:
    descriptor: int
    projected_path: str
    digest: str


@dataclass(frozen=True)
class _EmptyDirectory:
    descriptor: int
    projected_path: str
    identity: tuple[int, int]


@dataclass
class _BoundedCapture:
    limit: int
    data: bytearray = field(default_factory=bytearray)
    exceeded: bool = False
    failed: bool = False


def _require(condition: bool, detail: str) -> None:
    if not condition:
        raise KimiDesignerError(detail)


def _canonical_user_home() -> Path:
    if os.name == "nt":
        value = os.environ.get("USERPROFILE")
        _require(bool(value), "The canonical Windows user home is unavailable.")
        candidate = Path(value)  # type: ignore[arg-type]
    else:
        try:
            import pwd

            candidate = Path(pwd.getpwuid(os.getuid()).pw_dir)
        except (KeyError, OSError) as exc:
            raise KimiDesignerError(
                "The canonical operating-system user home is unavailable."
            ) from exc
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise KimiDesignerError(
            "The canonical operating-system user home is unavailable."
        ) from exc
    _require(resolved.is_dir(), "The canonical user home is not a directory.")
    return resolved


def _safe_regular(path: Path, *, private: bool) -> os.stat_result:
    try:
        info = path.lstat()
    except OSError as exc:
        raise KimiDesignerError("A required Kimi Code file is unavailable.") from exc
    _require(stat.S_ISREG(info.st_mode), "A required Kimi Code file is unsafe.")
    _require(info.st_nlink == 1, "A required Kimi Code file has multiple links.")
    if os.name != "nt":
        _require(
            info.st_uid == os.getuid(), "A required Kimi Code file has another owner."
        )
        if private:
            _require(
                stat.S_IMODE(info.st_mode) & 0o077 == 0,
                "Kimi Code OAuth credentials have unsafe permissions.",
            )
    return info


def _safe_directory(path: Path, *, private: bool) -> os.stat_result:
    try:
        info = path.lstat()
    except OSError as exc:
        raise KimiDesignerError(
            "A required Kimi Code directory is unavailable."
        ) from exc
    _require(stat.S_ISDIR(info.st_mode), "A required Kimi Code directory is unsafe.")
    if os.name != "nt":
        _require(
            info.st_uid == os.getuid(),
            "A required Kimi Code directory has another owner.",
        )
        if private:
            _require(
                stat.S_IMODE(info.st_mode) & 0o077 == 0,
                "The Kimi Code OAuth directory has unsafe permissions.",
            )
    return info


def _descriptor_root() -> str:
    candidate = "/proc/self/fd"
    _require(
        Path(candidate).is_dir(),
        "This Linux host cannot bind open file descriptors.",
    )
    return candidate


class _LinuxStatFs(ctypes.Structure):
    _fields_ = (
        ("f_type", ctypes.c_long),
        ("f_bsize", ctypes.c_long),
        ("f_blocks", ctypes.c_ulong),
        ("f_bfree", ctypes.c_ulong),
        ("f_bavail", ctypes.c_ulong),
        ("f_files", ctypes.c_ulong),
        ("f_ffree", ctypes.c_ulong),
        ("f_fsid", ctypes.c_int * 2),
        ("f_namelen", ctypes.c_long),
        ("f_frsize", ctypes.c_long),
        ("f_flags", ctypes.c_long),
        ("f_spare", ctypes.c_long * 4),
    )


def _volatile_temp_root() -> Path:
    root = Path("/dev/shm")
    try:
        info = root.lstat()
        libc = ctypes.CDLL(None, use_errno=True)
        statfs = libc.statfs
        statfs.argtypes = (ctypes.c_char_p, ctypes.POINTER(_LinuxStatFs))
        statfs.restype = ctypes.c_int
        observed = _LinuxStatFs()
        result = statfs(os.fsencode(root), ctypes.byref(observed))
    except (AttributeError, OSError) as exc:
        raise KimiDesignerError(
            "This Linux host lacks volatile Kimi state isolation."
        ) from exc
    _require(
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == 0
        and stat.S_IMODE(info.st_mode) & stat.S_ISVTX != 0
        and result == 0
        and observed.f_type == _TMPFS_MAGIC,
        "This Linux host lacks volatile Kimi state isolation.",
    )
    return root


def _write_temp_marker(root: Path) -> None:
    descriptor = -1
    try:
        descriptor = os.open(
            root / _TEMP_MARKER,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
        )
        _write_descriptor(
            descriptor,
            _TEMP_MARKER_BYTES,
            detail="The volatile Kimi state marker could not be created.",
        )
        os.fchmod(descriptor, 0o600)
        os.fsync(descriptor)
    except OSError as exc:
        raise KimiDesignerError(
            "The volatile Kimi state marker could not be created."
        ) from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)


@contextmanager
def _open_volatile_state_directory() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(
        prefix=_VOLATILE_TEMP_PREFIX,
        dir=_volatile_temp_root(),
    ) as directory:
        root = Path(directory)
        descriptor = -1
        try:
            descriptor = os.open(
                root,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            )
            opened = os.fstat(descriptor)
            _require(
                stat.S_ISDIR(opened.st_mode)
                and opened.st_uid == os.getuid()
                and stat.S_IMODE(opened.st_mode) == 0o700,
                "The volatile Kimi state directory is unsafe.",
            )
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _write_temp_marker(root)
            yield root
        finally:
            if descriptor >= 0:
                os.close(descriptor)


def _recover_volatile_state_directories() -> None:
    _require(
        shutil.rmtree.avoids_symlink_attacks,
        "This Linux host lacks safe volatile-state recovery.",
    )
    parent = _volatile_temp_root()
    parent_descriptor = os.open(
        parent,
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
    )
    candidates = 0
    try:
        with os.scandir(parent_descriptor) as entries:
            for entry in entries:
                if not entry.name.startswith(_VOLATILE_TEMP_PREFIX):
                    continue
                candidates += 1
                _require(
                    candidates <= 64,
                    "RECOVERY_REQUIRED: too many volatile Kimi state directories.",
                )
                child_descriptor = -1
                marker_descriptor = -1
                try:
                    child_descriptor = os.open(
                        entry.name,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=parent_descriptor,
                    )
                    opened = os.fstat(child_descriptor)
                    _require(
                        stat.S_ISDIR(opened.st_mode)
                        and opened.st_uid == os.getuid()
                        and stat.S_IMODE(opened.st_mode) == 0o700,
                        "RECOVERY_REQUIRED: volatile Kimi state is unsafe.",
                    )
                    try:
                        fcntl.flock(
                            child_descriptor,
                            fcntl.LOCK_EX | fcntl.LOCK_NB,
                        )
                    except OSError:
                        continue
                    marker_descriptor = os.open(
                        _TEMP_MARKER,
                        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                        dir_fd=child_descriptor,
                    )
                    marker_info = os.fstat(marker_descriptor)
                    _require(
                        stat.S_ISREG(marker_info.st_mode)
                        and marker_info.st_nlink == 1
                        and marker_info.st_uid == os.getuid()
                        and stat.S_IMODE(marker_info.st_mode) == 0o600
                        and _read_descriptor(
                            marker_descriptor,
                            limit=len(_TEMP_MARKER_BYTES),
                            detail="RECOVERY_REQUIRED: volatile Kimi marker changed.",
                        )
                        == _TEMP_MARKER_BYTES,
                        "RECOVERY_REQUIRED: volatile Kimi state is not owned.",
                    )
                    shutil.rmtree(entry.name, dir_fd=parent_descriptor)
                except FileNotFoundError:
                    continue
                finally:
                    if marker_descriptor >= 0:
                        os.close(marker_descriptor)
                    if child_descriptor >= 0:
                        os.close(child_descriptor)
    finally:
        os.close(parent_descriptor)


def _source_state(kimi_home: Path) -> _SourceState:
    credentials = _safe_directory(kimi_home / "credentials", private=True)
    _safe_regular(kimi_home / "credentials" / "kimi-code.json", private=True)
    return _SourceState(
        credentials_dir=(credentials.st_dev, credentials.st_ino),
    )


def _verify_source_state(kimi_home: Path, expected: _SourceState) -> None:
    observed = _source_state(kimi_home)
    _require(
        observed.credentials_dir == expected.credentials_dir,
        "The Kimi Code OAuth directory changed during use.",
    )


def resolve_kimi() -> tuple[Path, Path]:
    """Resolve only the official per-user Kimi Code installation."""

    _require(
        os.name == "posix" and sys.platform.startswith("linux"),
        "The sealed Kimi Code adapter currently requires Linux.",
    )
    _require(
        all(
            hasattr(os, name)
            for name in (
                "getpgid",
                "killpg",
                "waitid",
                "P_PID",
                "WEXITED",
                "WNOHANG",
                "WNOWAIT",
            )
        ),
        "This POSIX host lacks race-safe process-group containment.",
    )
    _require(
        hasattr(os, "pidfd_open"),
        "This Linux host lacks race-safe parent-lifetime containment.",
    )
    _require(
        all(hasattr(os, name) for name in ("O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK")),
        "This POSIX host lacks no-follow descriptor traversal.",
    )
    _require(
        hasattr(os, "memfd_create")
        and hasattr(os, "MFD_ALLOW_SEALING")
        and fcntl is not None
        and all(
            hasattr(fcntl, name)
            for name in (
                "F_ADD_SEALS",
                "F_GET_SEALS",
                "F_SEAL_SEAL",
                "F_SEAL_SHRINK",
                "F_SEAL_GROW",
                "F_SEAL_WRITE",
            )
        ),
        "This Linux host lacks immutable executable sealing.",
    )
    _descriptor_root()
    parent_pidfd = _open_parent_pidfd(os.getpid())
    try:
        _parent_death_preexec(os.getpid(), parent_pidfd)
    finally:
        os.close(parent_pidfd)
    _recover_volatile_state_directories()
    user_home = _canonical_user_home()
    kimi_home = user_home / ".kimi-code"
    candidate = kimi_home / "bin" / "kimi"
    try:
        info = candidate.lstat()
    except OSError as exc:
        raise KimiDesignerError(
            "Kimi Code CLI is not installed in the audited per-user location."
        ) from exc
    _require(
        stat.S_ISREG(info.st_mode) and info.st_nlink == 1,
        "The Kimi Code executable is unsafe.",
    )
    if os.name != "nt":
        _require(
            info.st_uid == os.getuid(), "The Kimi Code executable has another owner."
        )
        _require(
            stat.S_IMODE(info.st_mode) & 0o022 == 0,
            "The Kimi Code executable is writable by another user.",
        )
    try:
        target = candidate.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise KimiDesignerError("The Kimi Code executable is unsafe.") from exc
    _require(target == candidate, "The Kimi Code executable must not be a symlink.")
    return target, kimi_home


def _fingerprint_descriptor(descriptor: int) -> tuple[str, tuple[int, int, int, int]]:
    try:
        before = os.fstat(descriptor)
        _require(
            before.st_size <= MAX_EXECUTABLE_BYTES,
            "The Kimi Code executable exceeded its sealed size limit.",
        )
        os.lseek(descriptor, 0, os.SEEK_SET)
        digest = hashlib.sha256()
        size = 0
        while True:
            chunk = os.read(
                descriptor,
                min(1024 * 1024, MAX_EXECUTABLE_BYTES + 1 - size),
            )
            if not chunk:
                break
            size += len(chunk)
            _require(
                size <= MAX_EXECUTABLE_BYTES,
                "The Kimi Code executable exceeded its sealed size limit.",
            )
            digest.update(chunk)
        after = os.fstat(descriptor)
        _require(
            after.st_size <= MAX_EXECUTABLE_BYTES,
            "The Kimi Code executable exceeded its sealed size limit.",
        )
        os.lseek(descriptor, 0, os.SEEK_SET)
    except OSError as exc:
        raise KimiDesignerError(
            "The Kimi Code executable could not be attested."
        ) from exc
    identity = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
    _require(
        identity == (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns),
        "CLI_CHANGED: Kimi Code changed while being attested.",
    )
    return digest.hexdigest(), identity


def _write_descriptor(descriptor: int, value: bytes, *, detail: str) -> None:
    view = memoryview(value)
    try:
        while view:
            written = os.write(descriptor, view)
            _require(written > 0, detail)
            view = view[written:]
        os.lseek(descriptor, 0, os.SEEK_SET)
    except OSError as exc:
        raise KimiDesignerError(detail) from exc


def _read_descriptor(descriptor: int, *, limit: int, detail: str) -> bytes:
    chunks: list[bytes] = []
    size = 0
    try:
        os.lseek(descriptor, 0, os.SEEK_SET)
        while True:
            chunk = os.read(descriptor, min(64 * 1024, limit + 1 - size))
            if not chunk:
                break
            size += len(chunk)
            _require(size <= limit, detail)
            chunks.append(chunk)
        os.lseek(descriptor, 0, os.SEEK_SET)
    except OSError as exc:
        raise KimiDesignerError(detail) from exc
    return b"".join(chunks)


def _required_seals() -> int:
    _require(fcntl is not None, "This Linux host lacks immutable file sealing.")
    return (
        fcntl.F_SEAL_WRITE | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SEAL
    )


def _seal_descriptor(descriptor: int, *, detail: str) -> None:
    _require(fcntl is not None, detail)
    required = _required_seals()
    try:
        fcntl.fcntl(descriptor, fcntl.F_ADD_SEALS, required)
        observed = fcntl.fcntl(descriptor, fcntl.F_GET_SEALS)
    except OSError as exc:
        raise KimiDesignerError(detail) from exc
    _require(observed & required == required, detail)


@contextmanager
def _open_sealed_input(value: bytes, *, name: str) -> Iterator[_SealedInput]:
    descriptor = -1
    digest = hashlib.sha256(value).hexdigest()
    try:
        try:
            descriptor = os.memfd_create(
                name,
                flags=os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING,
            )
            _write_descriptor(
                descriptor,
                value,
                detail="A sealed Kimi Code control could not be created.",
            )
            os.fchmod(descriptor, 0o400)
            _seal_descriptor(
                descriptor,
                detail="A sealed Kimi Code control is not immutable.",
            )
        except OSError as exc:
            raise KimiDesignerError(
                "A sealed Kimi Code control could not be created."
            ) from exc
        sealed = _SealedInput(
            descriptor=descriptor,
            projected_path=f"{_descriptor_root()}/{descriptor}",
            digest=digest,
        )
        yield sealed
        try:
            observed = _read_descriptor(
                descriptor,
                limit=len(value),
                detail="A sealed Kimi Code control changed during use.",
            )
            seals = fcntl.fcntl(descriptor, fcntl.F_GET_SEALS)
        except OSError as exc:
            raise KimiDesignerError(
                "A sealed Kimi Code control changed during use."
            ) from exc
        _require(
            observed == value
            and hashlib.sha256(observed).hexdigest() == digest
            and seals & _required_seals() == _required_seals(),
            "A sealed Kimi Code control changed during use.",
        )
    finally:
        if descriptor >= 0:
            os.close(descriptor)


@contextmanager
def _open_empty_directory(parent: Path, *, name: str) -> Iterator[_EmptyDirectory]:
    path = parent / name
    descriptor = -1
    try:
        try:
            path.mkdir(mode=0o700)
            path.chmod(0o500)
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            if hasattr(os, "O_CLOEXEC"):
                flags |= os.O_CLOEXEC
            descriptor = os.open(path, flags)
            opened = os.fstat(descriptor)
            _require_owned_descriptor(opened, directory=True)
            _require(
                stat.S_IMODE(opened.st_mode) == 0o500,
                "The sealed Kimi Code skills directory is writable.",
            )
            _verify_empty_descriptor_directory(descriptor)
            path.rmdir()
        except OSError as exc:
            raise KimiDesignerError(
                "The sealed Kimi Code skills directory is unavailable."
            ) from exc
        identity = (opened.st_dev, opened.st_ino)
        empty = _EmptyDirectory(
            descriptor=descriptor,
            projected_path=f"{_descriptor_root()}/{descriptor}",
            identity=identity,
        )
        yield empty
        after = os.fstat(descriptor)
        _require(
            stat.S_ISDIR(after.st_mode)
            and (after.st_dev, after.st_ino) == identity
            and after.st_nlink == 0,
            "The sealed Kimi Code skills directory changed during use.",
        )
        _require(
            stat.S_IMODE(after.st_mode) == 0o500,
            "The sealed Kimi Code skills directory became writable.",
        )
        _verify_empty_descriptor_directory(descriptor)
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _verify_empty_descriptor_directory(descriptor: int) -> None:
    try:
        with os.scandir(descriptor) as entries:
            _require(
                next(entries, None) is None,
                "The sealed Kimi Code skills directory is not empty.",
            )
    except OSError as exc:
        raise KimiDesignerError(
            "The sealed Kimi Code skills directory could not be inspected."
        ) from exc


@contextmanager
def _open_executable(path: Path) -> Iterator[_Executable]:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    try:
        source_descriptor = os.open(path, flags)
    except OSError as exc:
        raise KimiDesignerError(
            "The Kimi Code executable could not be opened safely."
        ) from exc
    snapshot_descriptor = -1
    try:
        opened = os.fstat(source_descriptor)
        current = path.lstat()
        _require(
            stat.S_ISREG(opened.st_mode)
            and opened.st_nlink == 1
            and (opened.st_dev, opened.st_ino) == (current.st_dev, current.st_ino),
            "The Kimi Code executable changed before use.",
        )
        _require(
            opened.st_uid == os.getuid(), "The Kimi Code executable has another owner."
        )
        _require(
            stat.S_IMODE(opened.st_mode) & 0o022 == 0,
            "The Kimi Code executable is writable by another user.",
        )
        digest, identity = _fingerprint_descriptor(source_descriptor)
        try:
            snapshot_descriptor = os.memfd_create(
                "codex-kimi-code",
                flags=os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING,
            )
            os.lseek(source_descriptor, 0, os.SEEK_SET)
            copied = 0
            while True:
                chunk = os.read(
                    source_descriptor,
                    min(1024 * 1024, MAX_EXECUTABLE_BYTES + 1 - copied),
                )
                if not chunk:
                    break
                copied += len(chunk)
                _require(
                    copied <= MAX_EXECUTABLE_BYTES,
                    "The Kimi Code executable exceeded its sealed size limit.",
                )
                view = memoryview(chunk)
                while view:
                    written = os.write(snapshot_descriptor, view)
                    _require(written > 0, "The Kimi Code snapshot write stalled.")
                    view = view[written:]
            os.lseek(source_descriptor, 0, os.SEEK_SET)
            os.lseek(snapshot_descriptor, 0, os.SEEK_SET)
            _require(
                os.fstat(snapshot_descriptor).st_size == copied,
                "The Kimi Code executable snapshot size drifted.",
            )
            digest_after_copy, identity_after_copy = _fingerprint_descriptor(
                source_descriptor
            )
            _require(
                digest_after_copy == digest and identity_after_copy == identity,
                "CLI_CHANGED: Kimi Code changed while being snapshotted.",
            )
            os.fchmod(snapshot_descriptor, 0o500)
            _seal_descriptor(
                snapshot_descriptor,
                detail="The Kimi Code executable snapshot is not immutable.",
            )
        except (OSError, ValueError) as exc:
            raise KimiDesignerError(
                "The Kimi Code executable could not be snapshotted safely."
            ) from exc
        snapshot_digest, snapshot_identity = _fingerprint_descriptor(
            snapshot_descriptor
        )
        _require(
            snapshot_digest == digest,
            "The Kimi Code executable snapshot differs from its source.",
        )
        fd_root = _descriptor_root()
        sealed = _Executable(
            source=path,
            descriptor=snapshot_descriptor,
            launch_path=f"{fd_root}/{snapshot_descriptor}",
            digest=digest,
            source_identity=identity,
        )
        try:
            yield sealed
        finally:
            digest_after, identity_after = _fingerprint_descriptor(snapshot_descriptor)
            _require(
                digest_after == digest and identity_after[:3] == snapshot_identity[:3],
                "CLI_CHANGED: sealed Kimi Code snapshot changed during use.",
            )
            _require(
                fcntl.fcntl(snapshot_descriptor, fcntl.F_GET_SEALS) & _required_seals()
                == _required_seals(),
                "CLI_CHANGED: Kimi Code executable seals changed during use.",
            )
            source_digest_after, source_identity_after = _fingerprint_descriptor(
                source_descriptor
            )
            _require(
                source_digest_after == digest and source_identity_after == identity,
                "CLI_CHANGED: Kimi Code source changed during use.",
            )
            try:
                source_after = path.lstat()
            except OSError as exc:
                raise KimiDesignerError(
                    "CLI_CHANGED: Kimi Code source path changed."
                ) from exc
            _require(
                (
                    source_after.st_dev,
                    source_after.st_ino,
                    source_after.st_size,
                    source_after.st_mtime_ns,
                )
                == identity,
                "CLI_CHANGED: Kimi Code source path changed.",
            )
    finally:
        if snapshot_descriptor >= 0:
            os.close(snapshot_descriptor)
        os.close(source_descriptor)


def _refresh_stage_name(source_name: str) -> str:
    return f".{source_name}.codex-orchestration-refresh"


def _recover_refresh_stage(
    directory_descriptor: int,
    source_name: str,
    *,
    writable: bool,
) -> None:
    stage_name = _refresh_stage_name(source_name)
    try:
        info = os.stat(
            stage_name,
            dir_fd=directory_descriptor,
            follow_symlinks=False,
        )
    except FileNotFoundError:
        return
    except OSError as exc:
        raise KimiDesignerError(
            "RECOVERY_REQUIRED: Kimi Code OAuth refresh staging is ambiguous."
        ) from exc
    _require(
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and info.st_uid == os.getuid()
        and stat.S_IMODE(info.st_mode) == 0o600
        and info.st_size <= MAX_CREDENTIAL_BYTES,
        "RECOVERY_REQUIRED: Kimi Code OAuth refresh staging is unsafe.",
    )
    _require(
        writable,
        "RECOVERY_REQUIRED: a stale Kimi Code OAuth refresh requires invoke recovery.",
    )
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    descriptor = -1
    try:
        descriptor = os.open(stage_name, flags, dir_fd=directory_descriptor)
        opened = os.fstat(descriptor)
        _require(
            (opened.st_dev, opened.st_ino) == (info.st_dev, info.st_ino),
            "RECOVERY_REQUIRED: Kimi Code OAuth refresh staging changed.",
        )
        value = _read_descriptor(
            descriptor,
            limit=MAX_CREDENTIAL_BYTES,
            detail="RECOVERY_REQUIRED: Kimi Code OAuth refresh staging is oversized.",
        )
        _validate_oauth_bytes(value)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    current = os.stat(
        stage_name,
        dir_fd=directory_descriptor,
        follow_symlinks=False,
    )
    _require(
        (
            current.st_dev,
            current.st_ino,
            current.st_size,
            current.st_mtime_ns,
        )
        == (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns),
        "RECOVERY_REQUIRED: Kimi Code OAuth refresh staging changed.",
    )
    os.unlink(stage_name, dir_fd=directory_descriptor)
    os.fsync(directory_descriptor)


@contextmanager
def _open_credential(
    path: Path,
    *,
    writable: bool,
    expected_directory_identity: tuple[int, int] | None = None,
) -> Iterator[_Credential]:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    if hasattr(os, "O_CLOEXEC"):
        directory_flags |= os.O_CLOEXEC
    directory_descriptor = -1
    source_descriptor = -1
    try:
        directory_descriptor = os.open(path.parent, directory_flags)
        directory = os.fstat(directory_descriptor)
        _require(
            stat.S_ISDIR(directory.st_mode)
            and directory.st_uid == os.getuid()
            and stat.S_IMODE(directory.st_mode) & 0o077 == 0,
            "The Kimi Code OAuth directory is unsafe.",
        )
        if expected_directory_identity is not None:
            _require(
                (directory.st_dev, directory.st_ino) == expected_directory_identity,
                "The Kimi Code OAuth directory changed before use.",
            )
        fcntl.flock(
            directory_descriptor,
            (fcntl.LOCK_EX if writable else fcntl.LOCK_SH) | fcntl.LOCK_NB,
        )
        _recover_refresh_stage(
            directory_descriptor,
            path.name,
            writable=writable,
        )
        source_descriptor = os.open(
            path.name,
            flags,
            dir_fd=directory_descriptor,
        )
    except KimiDesignerError:
        if source_descriptor >= 0:
            os.close(source_descriptor)
        if directory_descriptor >= 0:
            os.close(directory_descriptor)
        raise
    except OSError as exc:
        if source_descriptor >= 0:
            os.close(source_descriptor)
        if directory_descriptor >= 0:
            os.close(directory_descriptor)
        raise KimiDesignerError(
            "Kimi Code OAuth credentials could not be opened safely."
        ) from exc
    descriptor = -1
    try:
        try:
            fcntl.flock(
                source_descriptor,
                (fcntl.LOCK_EX if writable else fcntl.LOCK_SH) | fcntl.LOCK_NB,
            )
        except OSError as exc:
            raise KimiDesignerError(
                "Kimi Code OAuth credentials are already in use."
            ) from exc
        opened = os.fstat(source_descriptor)
        current = os.stat(
            path.name,
            dir_fd=directory_descriptor,
            follow_symlinks=False,
        )
        _require(
            stat.S_ISREG(opened.st_mode)
            and opened.st_nlink == 1
            and (opened.st_dev, opened.st_ino) == (current.st_dev, current.st_ino),
            "Kimi Code OAuth credentials changed before use.",
        )
        _require(
            opened.st_uid == os.getuid() and stat.S_IMODE(opened.st_mode) & 0o077 == 0,
            "Kimi Code OAuth credentials are unsafe.",
        )
        identity = (
            opened.st_dev,
            opened.st_ino,
            opened.st_size,
            opened.st_mtime_ns,
        )
        source_value = _read_descriptor(
            source_descriptor,
            limit=MAX_CREDENTIAL_BYTES,
            detail="Kimi Code OAuth credentials exceeded their sealed limit.",
        )
        _validate_oauth_bytes(source_value)
        source_digest = hashlib.sha256(source_value).hexdigest()
        try:
            descriptor = os.memfd_create(
                "codex-kimi-oauth",
                flags=os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING,
            )
            _write_descriptor(
                descriptor,
                source_value,
                detail="Kimi Code OAuth credentials could not be isolated.",
            )
            # Kimi 0.29.2 refreshes file-backed OAuth with mkstemp + os.replace,
            # so even invoke can keep the inherited source snapshot immutable.
            # A valid replacement is collected from the isolated directory and
            # reconciled by the adapter only after every other check succeeds.
            os.fchmod(descriptor, 0o400)
            _seal_descriptor(
                descriptor,
                detail="The Kimi Code OAuth snapshot is not immutable.",
            )
        except OSError as exc:
            raise KimiDesignerError(
                "Kimi Code OAuth credentials could not be isolated."
            ) from exc
        credential = _Credential(
            source=path,
            source_descriptor=source_descriptor,
            descriptor=descriptor,
            projected_path=f"{_descriptor_root()}/{descriptor}",
            source_identity=identity,
            source_digest=source_digest,
            directory_identity=(directory.st_dev, directory.st_ino),
            writable=writable,
        )
        try:
            yield credential
        finally:
            source_after = os.fstat(source_descriptor)
            current_after = os.stat(
                path.name,
                dir_fd=directory_descriptor,
                follow_symlinks=False,
            )
            expected_path_identity = credential.committed_identity or identity
            _require(
                stat.S_ISREG(source_after.st_mode)
                and source_after.st_nlink
                == (0 if credential.committed_identity is not None else 1)
                and source_after.st_uid == os.getuid()
                and stat.S_IMODE(source_after.st_mode) & 0o077 == 0
                and (
                    source_after.st_dev,
                    source_after.st_ino,
                    source_after.st_size,
                    source_after.st_mtime_ns,
                )
                == identity
                and (
                    current_after.st_dev,
                    current_after.st_ino,
                    current_after.st_size,
                    current_after.st_mtime_ns,
                )
                == expected_path_identity,
                "Kimi Code OAuth credentials changed during use.",
            )
            source_observed = _read_descriptor(
                source_descriptor,
                limit=MAX_CREDENTIAL_BYTES,
                detail="Kimi Code OAuth credentials changed during use.",
            )
            _require(
                hashlib.sha256(source_observed).hexdigest() == source_digest,
                "Kimi Code OAuth credentials changed during use.",
            )
            projected = _read_descriptor(
                descriptor,
                limit=MAX_CREDENTIAL_BYTES,
                detail="The isolated Kimi Code OAuth snapshot is unsafe.",
            )
            _validate_oauth_bytes(projected)
            _require(
                fcntl.fcntl(descriptor, fcntl.F_GET_SEALS) & _required_seals()
                == _required_seals(),
                "The Kimi Code OAuth snapshot changed during use.",
            )
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if source_descriptor >= 0:
            os.close(source_descriptor)
        if directory_descriptor >= 0:
            os.close(directory_descriptor)


def _validate_oauth_bytes(value: bytes) -> None:
    text = _decode_bounded(
        value,
        limit=MAX_CREDENTIAL_BYTES,
        label="OAuth credential",
    )
    oauth = _load_strict_json(
        text,
        detail="Kimi Code OAuth credentials are malformed.",
    )
    _require(
        type(oauth) is dict and set(oauth) == _OAUTH_KEYS,
        "Kimi Code OAuth credential schema drifted.",
    )
    for key in ("access_token", "refresh_token", "scope", "token_type"):
        _require(
            type(oauth.get(key)) is str and bool(oauth[key]),
            "Kimi Code OAuth credential schema drifted.",
        )
    for key in ("expires_at", "expires_in"):
        number = oauth.get(key)
        _require(
            type(number) in {int, float} and math.isfinite(number) and number >= 0,
            "Kimi Code OAuth credential schema drifted.",
        )


def _oauth_secret_values(value: bytes) -> frozenset[str]:
    _validate_oauth_bytes(value)
    oauth = _load_strict_json(
        value.decode("utf-8", errors="strict"),
        detail="Kimi Code OAuth credentials are malformed.",
    )
    return frozenset((oauth["access_token"], oauth["refresh_token"]))


def _reject_credential_disclosure(handoff: str, *credentials: bytes) -> None:
    secrets = {
        secret for value in credentials for secret in _oauth_secret_values(value)
    }
    _require(
        not any(secret in handoff for secret in secrets),
        "Kimi Code returned credential material instead of a design handoff.",
    )


def _verify_live_credential_source(credential: _Credential) -> None:
    """Revalidate the live OAuth path immediately before a billable call."""

    try:
        directory_before = credential.source.parent.lstat()
        path_before = credential.source.lstat()
        source_before = os.fstat(credential.source_descriptor)
        observed = _read_descriptor(
            credential.source_descriptor,
            limit=MAX_CREDENTIAL_BYTES,
            detail="Kimi Code OAuth credentials changed before the design handoff.",
        )
        source_after = os.fstat(credential.source_descriptor)
        path_after = credential.source.lstat()
        directory_after = credential.source.parent.lstat()
    except OSError as exc:
        raise KimiDesignerError(
            "Kimi Code OAuth credentials changed before the design handoff."
        ) from exc
    expected = credential.source_identity
    _require(
        stat.S_ISDIR(directory_before.st_mode)
        and stat.S_ISDIR(directory_after.st_mode)
        and (directory_before.st_dev, directory_before.st_ino)
        == credential.directory_identity
        == (directory_after.st_dev, directory_after.st_ino)
        and stat.S_ISREG(path_before.st_mode)
        and stat.S_ISREG(path_after.st_mode)
        and stat.S_ISREG(source_before.st_mode)
        and stat.S_ISREG(source_after.st_mode)
        and path_before.st_nlink == path_after.st_nlink == 1
        and source_before.st_nlink == source_after.st_nlink == 1
        and (
            path_before.st_dev,
            path_before.st_ino,
            path_before.st_size,
            path_before.st_mtime_ns,
        )
        == expected
        == (
            source_before.st_dev,
            source_before.st_ino,
            source_before.st_size,
            source_before.st_mtime_ns,
        )
        == (
            source_after.st_dev,
            source_after.st_ino,
            source_after.st_size,
            source_after.st_mtime_ns,
        )
        == (
            path_after.st_dev,
            path_after.st_ino,
            path_after.st_size,
            path_after.st_mtime_ns,
        )
        and hashlib.sha256(observed).hexdigest() == credential.source_digest,
        "Kimi Code OAuth credentials changed before the design handoff.",
    )


def _rename_exchange(
    source_directory: int,
    source_name: str,
    target_directory: int,
    target_name: str,
) -> None:
    """Atomically exchange two Linux directory entries without a clobber window."""

    libc = ctypes.CDLL(None, use_errno=True)
    try:
        renameat2 = libc.renameat2
    except AttributeError as exc:
        raise OSError("renameat2 is unavailable") from exc
    renameat2.argtypes = (
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    )
    renameat2.restype = ctypes.c_int
    result = renameat2(
        source_directory,
        os.fsencode(source_name),
        target_directory,
        os.fsencode(target_name),
        _RENAME_EXCHANGE,
    )
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def _attest_rename_exchange(parent: Path) -> None:
    """Require atomic refresh publication before credentials or a model call."""

    descriptor = -1
    try:
        _safe_directory(parent, private=True)
        with tempfile.TemporaryDirectory(
            prefix=".codex-kimi-rename-exchange-", dir=parent
        ) as directory:
            root = Path(directory)
            left = root / "left"
            right = root / "right"
            left.write_bytes(b"left")
            right.write_bytes(b"right")
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            if hasattr(os, "O_CLOEXEC"):
                flags |= os.O_CLOEXEC
            descriptor = os.open(root, flags)
            _rename_exchange(descriptor, left.name, descriptor, right.name)
            _require(
                left.read_bytes() == b"right" and right.read_bytes() == b"left",
                "This Linux host lacks atomic OAuth refresh publication.",
            )
    except (OSError, KimiDesignerError) as exc:
        raise KimiDesignerError(
            "This Linux host lacks atomic OAuth refresh publication."
        ) from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _open_parent_pidfd(expected_parent: int) -> int:
    """Open a stable Linux reference to the adapter process."""

    _require(
        hasattr(os, "pidfd_open"),
        "This Linux host lacks race-safe parent-lifetime containment.",
    )
    try:
        return os.pidfd_open(expected_parent, 0)
    except OSError as exc:
        raise KimiDesignerError(
            "This Linux host lacks race-safe parent-lifetime containment."
        ) from exc


def _parent_death_preexec(expected_parent: int, parent_pidfd: int) -> Any:
    """Build the minimal Linux pre-exec hook that binds Kimi to this adapter."""

    try:
        libc = ctypes.CDLL(None, use_errno=True)
        prctl = libc.prctl
    except (AttributeError, OSError) as exc:
        raise KimiDesignerError(
            "This Linux host lacks parent-death process containment."
        ) from exc
    prctl.argtypes = (
        ctypes.c_int,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
    )
    prctl.restype = ctypes.c_int

    def arm_parent_death_signal() -> None:
        if prctl(_PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0) != 0:
            os._exit(127)
        try:
            poller = select.poll()
            poller.register(
                parent_pidfd,
                select.POLLIN | select.POLLHUP | select.POLLERR | select.POLLNVAL,
            )
            parent_changed = os.getppid() != expected_parent
            original_parent_exited = bool(poller.poll(0))
        except BaseException:
            os._exit(127)
        finally:
            try:
                os.close(parent_pidfd)
            except OSError:
                pass
        if parent_changed or original_parent_exited:
            try:
                os.kill(os.getpid(), signal.SIGKILL)
            finally:
                os._exit(127)

    return arm_parent_death_signal


def _commit_credential(credential: _Credential, value: bytes) -> None:
    _require(credential.writable, "The Kimi Code OAuth snapshot is read-only.")
    _validate_oauth_bytes(value)
    candidate_digest = hashlib.sha256(value).hexdigest()
    if candidate_digest == credential.source_digest:
        return
    source_observed = _read_descriptor(
        credential.source_descriptor,
        limit=MAX_CREDENTIAL_BYTES,
        detail="Kimi Code OAuth credentials changed before refresh commit.",
    )
    _require(
        hashlib.sha256(source_observed).hexdigest() == credential.source_digest,
        "Kimi Code OAuth credentials changed before refresh commit.",
    )
    current = credential.source.lstat()
    _require(
        (
            current.st_dev,
            current.st_ino,
            current.st_size,
            current.st_mtime_ns,
        )
        == credential.source_identity,
        "Kimi Code OAuth credentials changed before refresh commit.",
    )
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    if hasattr(os, "O_CLOEXEC"):
        directory_flags |= os.O_CLOEXEC
    try:
        directory_descriptor = os.open(credential.source.parent, directory_flags)
    except OSError as exc:
        raise KimiDesignerError(
            "Kimi Code OAuth refresh could not be committed safely."
        ) from exc
    temporary_name = _refresh_stage_name(credential.source.name)
    temporary_descriptor = -1
    published = False
    exchanged = False
    try:
        directory = os.fstat(directory_descriptor)
        _require(
            (directory.st_dev, directory.st_ino) == credential.directory_identity,
            "Kimi Code OAuth directory changed before refresh commit.",
        )
        temporary_descriptor = os.open(
            temporary_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory_descriptor,
        )
        _write_descriptor(
            temporary_descriptor,
            value,
            detail="Kimi Code OAuth refresh could not be committed safely.",
        )
        os.fchmod(temporary_descriptor, 0o600)
        os.fsync(temporary_descriptor)
        replacement = os.fstat(temporary_descriptor)
        _require(
            stat.S_ISREG(replacement.st_mode)
            and replacement.st_nlink == 1
            and replacement.st_uid == os.getuid()
            and stat.S_IMODE(replacement.st_mode) == 0o600,
            "Kimi Code OAuth refresh staging is unsafe.",
        )
        current = os.stat(
            credential.source.name,
            dir_fd=directory_descriptor,
            follow_symlinks=False,
        )
        _require(
            (
                current.st_dev,
                current.st_ino,
                current.st_size,
                current.st_mtime_ns,
            )
            == credential.source_identity,
            "Kimi Code OAuth credentials changed before refresh commit.",
        )
        _rename_exchange(
            directory_descriptor,
            temporary_name,
            directory_descriptor,
            credential.source.name,
        )
        exchanged = True
        displaced = os.stat(
            temporary_name,
            dir_fd=directory_descriptor,
            follow_symlinks=False,
        )
        displaced_identity = (
            displaced.st_dev,
            displaced.st_ino,
            displaced.st_size,
            displaced.st_mtime_ns,
        )
        displaced_value = _read_descriptor(
            credential.source_descriptor,
            limit=MAX_CREDENTIAL_BYTES,
            detail="Kimi Code OAuth credentials changed during refresh publication.",
        )
        if (
            displaced_identity != credential.source_identity
            or hashlib.sha256(displaced_value).hexdigest() != credential.source_digest
        ):
            _rename_exchange(
                directory_descriptor,
                temporary_name,
                directory_descriptor,
                credential.source.name,
            )
            exchanged = False
            os.fsync(directory_descriptor)
            raise KimiDesignerError(
                "Kimi Code OAuth credentials changed during refresh publication."
            )
        credential.committed_identity = (
            replacement.st_dev,
            replacement.st_ino,
            replacement.st_size,
            replacement.st_mtime_ns,
        )
        os.fsync(directory_descriptor)
        committed = _safe_regular(credential.source, private=True)
        _require(
            (
                committed.st_dev,
                committed.st_ino,
                committed.st_size,
                committed.st_mtime_ns,
            )
            == credential.committed_identity,
            "Kimi Code OAuth refresh commit changed unexpectedly.",
        )
        os.unlink(temporary_name, dir_fd=directory_descriptor)
        exchanged = False
        published = True
        os.fsync(directory_descriptor)
    except OSError as exc:
        raise KimiDesignerError(
            "Kimi Code OAuth refresh could not be committed safely."
        ) from exc
    finally:
        cleanup_error: KimiDesignerError | None = None
        if temporary_descriptor >= 0:
            os.close(temporary_descriptor)
        if exchanged and not published:
            try:
                current = os.stat(
                    credential.source.name,
                    dir_fd=directory_descriptor,
                    follow_symlinks=False,
                )
                replacement_identity = (
                    replacement.st_dev,
                    replacement.st_ino,
                    replacement.st_size,
                    replacement.st_mtime_ns,
                )
                current_identity = (
                    current.st_dev,
                    current.st_ino,
                    current.st_size,
                    current.st_mtime_ns,
                )
                if current_identity == replacement_identity:
                    _rename_exchange(
                        directory_descriptor,
                        temporary_name,
                        directory_descriptor,
                        credential.source.name,
                    )
                    exchanged = False
                    os.fsync(directory_descriptor)
                else:
                    displaced = os.stat(
                        temporary_name,
                        dir_fd=directory_descriptor,
                        follow_symlinks=False,
                    )
                    _require(
                        (displaced.st_dev, displaced.st_ino)
                        == credential.source_identity[:2],
                        "Kimi Code OAuth refresh recovery state is ambiguous.",
                    )
                    os.unlink(temporary_name, dir_fd=directory_descriptor)
                    exchanged = False
                    os.fsync(directory_descriptor)
            except (OSError, KimiDesignerError) as exc:
                cleanup_error = KimiDesignerError(
                    "Kimi Code OAuth refresh recovery did not complete safely."
                )
                cleanup_error.__cause__ = exc
        if not published and not exchanged:
            try:
                os.unlink(temporary_name, dir_fd=directory_descriptor)
            except FileNotFoundError:
                pass
            except OSError as exc:
                cleanup_error = KimiDesignerError(
                    "Kimi Code OAuth refresh staging could not be removed safely."
                )
                cleanup_error.__cause__ = exc
        os.close(directory_descriptor)
        if cleanup_error is not None:
            raise cleanup_error


def _minimal_environment(
    *, isolated_home: Path, isolated_kimi_home: Path, model_call: bool
) -> dict[str, str]:
    env: dict[str, str] = {}
    for name in ("LANG", "LC_ALL", "LC_CTYPE"):
        value = os.environ.get(name)
        if value:
            env[name] = value
    env["HOME"] = str(isolated_home)
    env["PATH"] = os.defpath
    try:
        import pwd

        identity = pwd.getpwuid(os.getuid()).pw_name
    except (KeyError, OSError) as exc:
        raise KimiDesignerError(
            "The canonical operating-system identity is unavailable."
        ) from exc
    env["USER"] = identity
    env["LOGNAME"] = identity
    isolated_temp = isolated_home / "tmp"
    env.update(
        {
            "KIMI_CODE_HOME": str(isolated_kimi_home),
            "KIMI_CODE_NO_AUTO_UPDATE": "1",
            "KIMI_DISABLE_TELEMETRY": "1",
            "KIMI_DISABLE_CRON": "1",
            "KIMI_CODE_BACKGROUND_KEEP_ALIVE_ON_EXIT": "0",
            "KIMI_LOG_LEVEL": "off",
            "NO_COLOR": "1",
            "CI": "1",
            "TMPDIR": str(isolated_temp),
            "TMP": str(isolated_temp),
            "TEMP": str(isolated_temp),
        }
    )
    if model_call:
        env.update(
            {
                "KIMI_CODE_EXPERIMENTAL_FLAG": "1",
                "KIMI_MODEL_THINKING_EFFORT": KIMI_EFFORT,
                "KIMI_MODEL_MAX_COMPLETION_TOKENS": "32768",
                "KIMI_LOOP_MAX_STEPS_PER_TURN": "1",
                "KIMI_LOOP_MAX_RETRIES_PER_STEP": "0",
            }
        )
    return env


def _decode_bounded(value: bytes, *, limit: int, label: str) -> str:
    _require(len(value) <= limit, f"Kimi Code {label} exceeded its sealed limit.")
    try:
        return value.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise KimiDesignerError(f"Kimi Code {label} was not valid UTF-8.") from exc


def _load_strict_json(value: str, *, detail: str) -> Any:
    def reject_constant(_: str) -> None:
        raise ValueError("non-finite JSON constant")

    def reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, item in pairs:
            if key in result:
                raise ValueError("duplicate JSON object key")
            result[key] = item
        return result

    try:
        return json.loads(
            value,
            parse_constant=reject_constant,
            object_pairs_hook=reject_duplicate_keys,
        )
    except (json.JSONDecodeError, ValueError) as exc:
        raise KimiDesignerError(detail) from exc


def _verify_empty_directory(path: Path) -> None:
    _safe_directory(path, private=True)
    try:
        with os.scandir(path) as entries:
            _require(
                next(entries, None) is None,
                "The sealed Kimi Code workspace is not empty.",
            )
    except OSError as exc:
        raise KimiDesignerError(
            "The sealed Kimi Code workspace could not be inspected."
        ) from exc


def _process_exited_without_reaping(process: subprocess.Popen[bytes]) -> bool:
    try:
        observed = os.waitid(
            os.P_PID,
            process.pid,
            os.WEXITED | os.WNOHANG | os.WNOWAIT,
        )
    except (ChildProcessError, OSError) as exc:
        raise KimiDesignerError(
            "The Kimi Code process state could not be observed safely."
        ) from exc
    if observed is None:
        return False
    _require(
        observed.si_pid == process.pid,
        "The Kimi Code process identity changed during use.",
    )
    return True


def _terminate_process(process: subprocess.Popen[bytes], process_group: int) -> None:
    try:
        os.killpg(process_group, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        pass
    try:
        process.kill()
    except (OSError, ProcessLookupError):
        pass


def _capture_pipe(
    pipe: Any,
    capture: _BoundedCapture,
    overflow: threading.Event,
) -> None:
    try:
        while True:
            chunk = pipe.read(_PIPE_CHUNK_BYTES)
            if not chunk:
                return
            remaining = capture.limit - len(capture.data)
            if len(chunk) > remaining:
                if remaining > 0:
                    capture.data.extend(chunk[:remaining])
                capture.exceeded = True
                overflow.set()
                return
            capture.data.extend(chunk)
    except (OSError, ValueError):
        capture.failed = True
        overflow.set()
    finally:
        try:
            pipe.close()
        except (OSError, ValueError):
            pass


def _wait_after_termination(process: subprocess.Popen[bytes]) -> None:
    try:
        process.wait(timeout=PROCESS_CLEANUP_SECONDS)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except (OSError, ProcessLookupError):
            pass
        try:
            process.wait(timeout=PROCESS_CLEANUP_SECONDS)
        except subprocess.TimeoutExpired:
            raise KimiDesignerError(
                "Kimi Code process cleanup did not complete."
            ) from None


def _cleanup_process(
    process: subprocess.Popen[bytes],
    process_group: int,
    readers: list[threading.Thread],
) -> None:
    # The leader has not been reaped yet, so its PID/PGID cannot be recycled before
    # this group signal. The audited, tool-free CLI keeps its workers in this group;
    # a publisher-compromised binary that deliberately creates a new session is
    # outside the local provenance boundary documented by the threat model.
    _terminate_process(process, process_group)
    cleanup_error: KimiDesignerError | None = None
    try:
        _wait_after_termination(process)
    except KimiDesignerError as exc:
        cleanup_error = exc

    for reader in readers:
        reader.join(timeout=PIPE_JOIN_SECONDS)
    if any(reader.is_alive() for reader in readers):
        _terminate_process(process, process_group)
        for pipe in (process.stdout, process.stderr):
            if pipe is None:
                continue
            try:
                pipe.close()
            except (OSError, ValueError):
                pass
        for reader in readers:
            reader.join(timeout=PIPE_JOIN_SECONDS)
        if any(reader.is_alive() for reader in readers):
            cleanup_error = KimiDesignerError(
                "Kimi Code process output cleanup did not complete."
            )
    if cleanup_error is not None:
        raise cleanup_error


def _run_bounded(
    command: list[str],
    *,
    executable: _Executable,
    credential: _Credential,
    env: dict[str, str],
    cwd: Path | None,
    timeout: float,
    stdout_limit: int,
    stderr_limit: int,
    control_descriptors: tuple[int, ...] = (),
) -> tuple[int, bytes, bytes]:
    _require(bool(command), "The sealed Kimi Code command is empty.")
    sealed_command = [executable.launch_path, *command[1:]]
    parent_pidfd = -1
    try:
        expected_parent = os.getpid()
        parent_pidfd = _open_parent_pidfd(expected_parent)
        preexec = _parent_death_preexec(expected_parent, parent_pidfd)
        process = subprocess.Popen(
            sealed_command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=cwd,
            shell=False,
            start_new_session=True,
            preexec_fn=preexec,
            pass_fds=(
                executable.descriptor,
                credential.descriptor,
                *control_descriptors,
                parent_pidfd,
            ),
        )
    except (OSError, ValueError, subprocess.SubprocessError, KimiDesignerError):
        raise KimiDesignerError(
            "Could not start the sealed Kimi Code process."
        ) from None
    finally:
        if parent_pidfd >= 0:
            os.close(parent_pidfd)
    # subprocess creates the new session before exec and reports a setsid failure
    # through Popen instead of returning. The unreaped leader therefore owns this
    # exact PID/PGID until unconditional cleanup completes.
    process_group = process.pid
    readers: list[threading.Thread] = []
    timed_out = False
    output_exceeded = False
    stdout = _BoundedCapture(stdout_limit)
    stderr = _BoundedCapture(stderr_limit)
    try:
        _require(
            process.stdout is not None and process.stderr is not None,
            "Kimi Code process output could not be captured.",
        )
        overflow = threading.Event()
        for pipe, capture in ((process.stdout, stdout), (process.stderr, stderr)):
            reader = threading.Thread(
                target=_capture_pipe,
                args=(pipe, capture, overflow),
                daemon=True,
            )
            reader.start()
            readers.append(reader)

        deadline = time.monotonic() + timeout
        while not _process_exited_without_reaping(process):
            if stdout.exceeded or stderr.exceeded:
                output_exceeded = True
                break
            if stdout.failed or stderr.failed:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            overflow.wait(min(0.05, remaining))
    finally:
        _cleanup_process(process, process_group, readers)

    if timed_out:
        raise KimiDesignerError("Kimi Code process timed out.") from None
    if output_exceeded or stdout.exceeded or stderr.exceeded:
        raise KimiDesignerError("Kimi Code process output exceeded its sealed limit.")
    if stdout.failed or stderr.failed:
        raise KimiDesignerError("Kimi Code process output capture failed.")
    return process.returncode, bytes(stdout.data), bytes(stderr.data)


def _run_probe(
    command: list[str],
    *,
    executable: _Executable,
    credential: _Credential,
    env: dict[str, str],
    workspace: Path,
    control_descriptors: tuple[int, ...],
) -> bytes:
    _verify_empty_directory(workspace)
    try:
        returncode, stdout, stderr = _run_bounded(
            command,
            executable=executable,
            credential=credential,
            env=env,
            cwd=workspace,
            timeout=PROBE_TIMEOUT_SECONDS,
            stdout_limit=64 * 1024,
            stderr_limit=MAX_STDERR_BYTES,
            control_descriptors=control_descriptors,
        )
    finally:
        _verify_empty_directory(workspace)
    if returncode != 0:
        raise KimiDesignerError(
            f"Kimi Code capability attestation exited with {returncode}; output withheld."
        )
    _decode_bounded(stderr, limit=MAX_STDERR_BYTES, label="probe error output")
    return stdout


def _attest_cli(
    executable: _Executable,
    *,
    credential: _Credential,
    env: dict[str, str],
    workspace: Path,
    control_descriptors: tuple[int, ...],
) -> str:
    digest, _ = _fingerprint_descriptor(executable.descriptor)
    _require(
        digest == executable.digest,
        "CLI_CHANGED: Kimi Code changed before attestation.",
    )
    version = _decode_bounded(
        _run_probe(
            [str(executable.source), "--version"],
            executable=executable,
            credential=credential,
            env=env,
            workspace=workspace,
            control_descriptors=control_descriptors,
        ),
        limit=512,
        label="version output",
    ).strip()
    _require(
        version == KIMI_CLI_VERSION, "The installed Kimi Code version is not audited."
    )
    help_text = _decode_bounded(
        _run_probe(
            [str(executable.source), "--help"],
            executable=executable,
            credential=credential,
            env=env,
            workspace=workspace,
            control_descriptors=control_descriptors,
        ),
        limit=64 * 1024,
        label="help output",
    )
    _require(
        all(control in help_text for control in _REQUIRED_HELP_CONTROLS),
        "The installed Kimi Code CLI lacks a required sealed control.",
    )
    digest_after, _ = _fingerprint_descriptor(executable.descriptor)
    _require(
        digest_after == digest,
        "CLI_CHANGED: Kimi Code changed during attestation.",
    )
    return digest


def _prepare_isolated_home(
    credential: _Credential,
    sealed_config: _SealedInput,
    isolated_home: Path,
) -> None:
    try:
        os.symlink(sealed_config.projected_path, isolated_home / "config.toml")
        credentials = isolated_home / "credentials"
        credentials.mkdir(mode=0o700)
        os.symlink(
            credential.projected_path,
            credentials / "kimi-code.json",
        )
    except OSError as exc:
        raise KimiDesignerError(
            "Could not isolate the Kimi Code login safely."
        ) from exc
    _verify_isolated_credential(
        isolated_home, credential=credential, allow_materialized=False
    )
    _verify_isolated_config(isolated_home, sealed_config=sealed_config)


def _verify_isolated_credential(
    isolated_home: Path, *, credential: _Credential, allow_materialized: bool
) -> None:
    credentials = isolated_home / "credentials"
    _safe_directory(credentials, private=True)
    try:
        _require(
            {entry.name for entry in os.scandir(credentials)} == {"kimi-code.json"},
            "The isolated Kimi Code credential directory changed.",
        )
    except OSError as exc:
        raise KimiDesignerError(
            "The isolated Kimi Code credential directory is unavailable."
        ) from exc
    projected = credentials / "kimi-code.json"
    try:
        info = projected.lstat()
    except OSError as exc:
        raise KimiDesignerError(
            "The isolated Kimi Code credential projection is unavailable."
        ) from exc
    if stat.S_ISLNK(info.st_mode):
        try:
            target = os.readlink(projected)
        except OSError as exc:
            raise KimiDesignerError(
                "The isolated Kimi Code credential projection is unsafe."
            ) from exc
        _require(
            target == credential.projected_path,
            "The isolated Kimi Code credential projection changed.",
        )
        return
    _require(
        allow_materialized,
        "The isolated Kimi Code credential projection changed.",
    )
    _safe_regular(projected, private=True)


def _collect_isolated_credential(
    isolated_home: Path,
    *,
    credential: _Credential,
    allow_materialized: bool,
) -> bytes:
    _verify_isolated_credential(
        isolated_home,
        credential=credential,
        allow_materialized=allow_materialized,
    )
    projected = isolated_home / "credentials" / "kimi-code.json"
    info = projected.lstat()
    if stat.S_ISLNK(info.st_mode):
        value = _read_descriptor(
            credential.descriptor,
            limit=MAX_CREDENTIAL_BYTES,
            detail="The isolated Kimi Code OAuth snapshot is unsafe.",
        )
    else:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC
        try:
            descriptor = os.open(projected, flags)
        except OSError as exc:
            raise KimiDesignerError(
                "The isolated Kimi Code OAuth refresh is unsafe."
            ) from exc
        try:
            opened = os.fstat(descriptor)
            _require(
                (opened.st_dev, opened.st_ino) == (info.st_dev, info.st_ino),
                "The isolated Kimi Code OAuth refresh changed during inspection.",
            )
            value = _read_descriptor(
                descriptor,
                limit=MAX_CREDENTIAL_BYTES,
                detail="The isolated Kimi Code OAuth refresh exceeded its limit.",
            )
        finally:
            os.close(descriptor)
    _validate_oauth_bytes(value)
    return value


def _verify_isolated_config(
    isolated_home: Path, *, sealed_config: _SealedInput
) -> None:
    config = isolated_home / "config.toml"
    try:
        info = config.lstat()
        target = os.readlink(config)
    except OSError as exc:
        raise KimiDesignerError(
            "The sealed Kimi Code configuration is unavailable."
        ) from exc
    _require(
        stat.S_ISLNK(info.st_mode) and target == sealed_config.projected_path,
        "The sealed Kimi Code configuration changed.",
    )
    observed = _read_descriptor(
        sealed_config.descriptor,
        limit=len(_SEALED_CONFIG.encode("utf-8")),
        detail="The sealed Kimi Code configuration changed.",
    )
    _require(
        observed == _SEALED_CONFIG.encode("utf-8"),
        "The sealed Kimi Code configuration changed.",
    )


def _provider_status(
    executable: _Executable,
    *,
    credential: _Credential,
    env: dict[str, str],
    isolated_home: Path,
    workspace: Path,
    sealed_config: _SealedInput,
) -> None:
    before_digest, _ = _fingerprint_descriptor(executable.descriptor)
    _require(
        before_digest == executable.digest,
        "CLI_CHANGED: Kimi Code changed before provider attestation.",
    )
    output = _decode_bounded(
        _run_probe(
            [str(executable.source), "provider", "list", "--json"],
            executable=executable,
            credential=credential,
            env=env,
            workspace=workspace,
            control_descriptors=(sealed_config.descriptor,),
        ),
        limit=64 * 1024,
        label="provider status",
    )
    after_digest, _ = _fingerprint_descriptor(executable.descriptor)
    _require(
        after_digest == executable.digest,
        "CLI_CHANGED: Kimi Code changed during provider attestation.",
    )
    _verify_isolated_config(isolated_home, sealed_config=sealed_config)
    _verify_isolated_credential(
        isolated_home, credential=credential, allow_materialized=False
    )
    value = _load_strict_json(output, detail="Kimi Code provider status is malformed.")
    _require(
        type(value) is dict and set(value) == {"providers", "models"},
        "Kimi Code provider status schema drifted.",
    )
    provider = value.get("providers")
    models = value.get("models")
    _require(
        type(provider) is dict
        and set(provider) == {KIMI_PROVIDER}
        and type(provider[KIMI_PROVIDER]) is dict
        and provider[KIMI_PROVIDER]
        == {
            "type": "kimi",
            "apiKey": "",
            "baseUrl": "https://api.kimi.com/coding/v1",
            "oauth": {"storage": "file", "key": "oauth/kimi-code"},
        },
        "Kimi Code managed OAuth provider drifted.",
    )
    _require(
        type(models) is dict
        and set(models) == {KIMI_MODEL_ALIAS}
        and type(models[KIMI_MODEL_ALIAS]) is dict
        and models[KIMI_MODEL_ALIAS]
        == {
            "provider": KIMI_PROVIDER,
            "model": KIMI_MODEL,
            "maxContextSize": 1048576,
            "capabilities": [
                "thinking",
                "always_thinking",
                "image_in",
                "video_in",
                "tool_use",
            ],
            "displayName": "K3",
            "supportEfforts": ["low", "high", "max"],
            "defaultEffort": "high",
        },
        "Kimi Code K3 alias is not bound to managed OAuth.",
    )


def status() -> dict[str, Any]:
    """Attest local CLI capabilities and OAuth readiness without a model call."""

    executable, source_home = resolve_kimi()
    source = _source_state(source_home)
    try:
        with (
            _open_credential(
                source_home / "credentials" / "kimi-code.json",
                writable=False,
                expected_directory_identity=source.credentials_dir,
            ) as credential,
            _open_sealed_input(
                _SEALED_CONFIG.encode("utf-8"), name="codex-kimi-config"
            ) as sealed_config,
            _open_volatile_state_directory() as root,
        ):
            isolated_kimi_home = root / "kimi-home"
            isolated_os_home = root / "os-home"
            workspace = root / "workspace"
            isolated_kimi_home.mkdir(mode=0o700)
            isolated_os_home.mkdir(mode=0o700)
            (isolated_os_home / "tmp").mkdir(mode=0o700)
            workspace.mkdir(mode=0o700)
            _prepare_isolated_home(credential, sealed_config, isolated_kimi_home)
            env = _minimal_environment(
                isolated_home=isolated_os_home,
                isolated_kimi_home=isolated_kimi_home,
                model_call=False,
            )
            with _open_executable(executable) as sealed_executable:
                digest = _attest_cli(
                    sealed_executable,
                    credential=credential,
                    env=env,
                    workspace=workspace,
                    control_descriptors=(sealed_config.descriptor,),
                )
                _provider_status(
                    sealed_executable,
                    credential=credential,
                    env=env,
                    isolated_home=isolated_kimi_home,
                    workspace=workspace,
                    sealed_config=sealed_config,
                )
    finally:
        _verify_source_state(source_home, source)
    return {
        "provider": KIMI_PROVIDER,
        "model": KIMI_MODEL,
        "model_alias": KIMI_MODEL_ALIAS,
        "effort": KIMI_EFFORT,
        "seat": "designer",
        "auth": "first_party_oauth_present_unverified",
        "auth_verified": False,
        "locally_ready": False,
        "cli_version": KIMI_CLI_VERSION,
        "cli_fingerprint": f"sha256:{digest}",
        "runtime_identity": "unverified",
        "runtime_model_confirmed": False,
        "model_call": False,
    }


def _run_kimi(
    command: list[str],
    *,
    executable: _Executable,
    credential: _Credential,
    env: dict[str, str],
    cwd: Path,
    control_descriptors: tuple[int, ...],
) -> tuple[int, bytes, bytes]:
    return _run_bounded(
        command,
        executable=executable,
        credential=credential,
        env=env,
        cwd=cwd,
        timeout=KIMI_TIMEOUT_SECONDS,
        stdout_limit=MAX_STDOUT_BYTES,
        stderr_limit=MAX_STDERR_BYTES,
        control_descriptors=control_descriptors,
    )


def _parse_stream(stdout: bytes) -> str:
    text = _decode_bounded(stdout, limit=MAX_STDOUT_BYTES, label="model output")
    events: list[dict[str, Any]] = []
    for line in io.StringIO(text):
        if not line.strip():
            continue
        _require(
            len(events) < MAX_STREAM_EVENTS,
            "Kimi Code returned an unsealed stream event.",
        )
        value = _load_strict_json(
            line, detail="Kimi Code returned malformed stream JSON."
        )
        _require(type(value) is dict, "Kimi Code returned an invalid stream event.")
        events.append(value)
    _require(bool(events), "Kimi Code returned no stream events.")

    versions = [event for event in events if event.get("type") == "system.version"]
    _require(
        len(versions) == 1
        and versions[0]
        == {"role": "meta", "type": "system.version", "version": KIMI_CLI_VERSION},
        "Kimi Code stream version metadata is invalid.",
    )
    resume = [event for event in events if event.get("type") == "session.resume_hint"]
    _require(len(resume) == 1, "Kimi Code stream session metadata is ambiguous.")
    _require(
        set(resume[0]) == {"role", "type", "session_id", "command", "content"}
        and resume[0].get("role") == "meta"
        and all(
            isinstance(resume[0].get(key), str) and bool(resume[0][key])
            for key in ("session_id", "command", "content")
        ),
        "Kimi Code stream session metadata is invalid.",
    )
    assistants = [event for event in events if event.get("role") == "assistant"]
    _require(len(assistants) == 1, "Kimi Code returned an ambiguous design handoff.")
    assistant = assistants[0]
    _require(
        set(assistant) == {"role", "content"}
        and isinstance(assistant.get("content"), str)
        and bool(assistant["content"].strip()),
        "Kimi Code returned an invalid design handoff.",
    )
    try:
        assistant["content"].encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise KimiDesignerError(
            "Kimi Code returned a design handoff with invalid Unicode."
        ) from exc
    _require(
        not any(
            event.get("role") == "tool" or "tool_calls" in event for event in events
        ),
        "Kimi Code attempted to use a tool.",
    )
    allowed_ids = {id(versions[0]), id(resume[0]), id(assistant)}
    _require(
        all(id(event) in allowed_ids for event in events),
        "Kimi Code returned an unsealed stream event.",
    )
    return assistant["content"].strip()


def _require_owned_descriptor(info: os.stat_result, *, directory: bool) -> None:
    expected = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    _require(expected, "Kimi Code session state contains an unsafe entry.")
    _require(info.st_uid == os.getuid(), "Kimi Code session state has another owner.")
    if not directory:
        _require(info.st_nlink == 1, "Kimi Code session file has multiple links.")


def _read_fd_bounded(descriptor: int, expected: os.stat_result) -> bytes:
    _require(
        expected.st_size <= MAX_WIRE_BYTES,
        "Kimi Code request trace exceeded its limit.",
    )
    chunks: list[bytes] = []
    size = 0
    try:
        while True:
            chunk = os.read(descriptor, min(64 * 1024, MAX_WIRE_BYTES + 1 - size))
            if not chunk:
                break
            size += len(chunk)
            _require(
                size <= MAX_WIRE_BYTES,
                "Kimi Code request trace exceeded its limit.",
            )
            chunks.append(chunk)
        after = os.fstat(descriptor)
    except OSError as exc:
        raise KimiDesignerError("Kimi Code request trace could not be read.") from exc
    _require(
        (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
        )
        == (
            expected.st_dev,
            expected.st_ino,
            expected.st_size,
            expected.st_mtime_ns,
        ),
        "Kimi Code request trace changed during inspection.",
    )
    return b"".join(chunks)


def _session_wire_candidates(
    isolated_kimi_home: Path,
) -> list[tuple[tuple[str, ...], bytes]]:
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    if hasattr(os, "O_CLOEXEC"):
        directory_flags |= os.O_CLOEXEC
        file_flags |= os.O_CLOEXEC
    try:
        home_fd = os.open(isolated_kimi_home, directory_flags)
    except OSError as exc:
        raise KimiDesignerError(
            "Kimi Code session root could not be opened safely."
        ) from exc
    stack: list[tuple[int, tuple[str, ...]]] = []
    try:
        home_info = os.fstat(home_fd)
        _require_owned_descriptor(home_info, directory=True)
        try:
            sessions_fd = os.open("sessions", directory_flags, dir_fd=home_fd)
        except OSError as exc:
            raise KimiDesignerError(
                "Kimi Code request trace is missing or unsafe."
            ) from exc
        try:
            _require_owned_descriptor(os.fstat(sessions_fd), directory=True)
        except BaseException:
            os.close(sessions_fd)
            raise
        stack.append((sessions_fd, ("sessions",)))
    finally:
        os.close(home_fd)

    candidates: list[tuple[tuple[str, ...], bytes]] = []
    observed_entries = 0
    try:
        while stack:
            directory_fd, parts = stack.pop()
            try:
                with os.scandir(directory_fd) as entries:
                    for entry in entries:
                        observed_entries += 1
                        _require(
                            observed_entries <= MAX_SESSION_ENTRIES,
                            "Kimi Code session state exceeded its sealed entry limit.",
                        )
                        try:
                            observed = entry.stat(follow_symlinks=False)
                        except OSError as exc:
                            raise KimiDesignerError(
                                "Kimi Code session state changed during inspection."
                            ) from exc
                        child_parts = (*parts, entry.name)
                        if stat.S_ISDIR(observed.st_mode):
                            try:
                                child_fd = os.open(
                                    entry.name, directory_flags, dir_fd=directory_fd
                                )
                            except OSError as exc:
                                raise KimiDesignerError(
                                    "Kimi Code session directory is unsafe."
                                ) from exc
                            try:
                                child_info = os.fstat(child_fd)
                                _require_owned_descriptor(child_info, directory=True)
                                _require(
                                    (child_info.st_dev, child_info.st_ino)
                                    == (observed.st_dev, observed.st_ino),
                                    "Kimi Code session directory changed during inspection.",
                                )
                            except BaseException:
                                os.close(child_fd)
                                raise
                            stack.append((child_fd, child_parts))
                            continue
                        _require_owned_descriptor(observed, directory=False)
                        _require(
                            entry.name != ".wire.jsonl",
                            "Kimi Code request trace path is hidden or ambiguous.",
                        )
                        if entry.name != "wire.jsonl":
                            continue
                        _require(
                            not candidates,
                            "Kimi Code request trace is missing or ambiguous.",
                        )
                        try:
                            wire_fd = os.open(
                                entry.name, file_flags, dir_fd=directory_fd
                            )
                        except OSError as exc:
                            raise KimiDesignerError(
                                "Kimi Code request trace is unsafe."
                            ) from exc
                        try:
                            wire_info = os.fstat(wire_fd)
                            _require_owned_descriptor(wire_info, directory=False)
                            _require(
                                (wire_info.st_dev, wire_info.st_ino)
                                == (observed.st_dev, observed.st_ino),
                                "Kimi Code request trace changed during inspection.",
                            )
                            candidates.append(
                                (child_parts, _read_fd_bounded(wire_fd, wire_info))
                            )
                        finally:
                            os.close(wire_fd)
            finally:
                os.close(directory_fd)
    finally:
        for descriptor, _ in stack:
            os.close(descriptor)
    return candidates


def _read_wire(isolated_kimi_home: Path) -> list[dict[str, Any]]:
    candidates = _session_wire_candidates(isolated_kimi_home)
    _require(len(candidates) == 1, "Kimi Code request trace is missing or ambiguous.")
    parts, raw = candidates[0]
    _require(
        len(parts) == 6
        and parts[0] == "sessions"
        and parts[3:] == ("agents", "main", "wire.jsonl"),
        "Kimi Code request trace path drifted.",
    )
    _require(
        all(part and not part.startswith(".") for part in parts[1:3]),
        "Kimi Code request trace path is hidden or malformed.",
    )
    text = _decode_bounded(raw, limit=MAX_WIRE_BYTES, label="request trace")
    records: list[dict[str, Any]] = []
    for line in io.StringIO(text):
        if not line.strip():
            continue
        _require(
            len(records) < MAX_WIRE_RECORDS,
            "Kimi Code request trace contains an unsealed record.",
        )
        value = _load_strict_json(line, detail="Kimi Code request trace is malformed.")
        _require(type(value) is dict, "Kimi Code request trace has an invalid record.")
        records.append(value)
    return records


def _attest_request_trace(isolated_kimi_home: Path) -> dict[str, str]:
    records = _read_wire(isolated_kimi_home)
    for record in records:
        record_type = record.get("type")
        _require(
            type(record_type) is str and bool(record_type),
            "Kimi Code request trace has an invalid record type.",
        )
        _require(
            record_type
            in _ALLOWED_LIFECYCLE_RECORD_TYPES | {"llm.request", "llm.tools_snapshot"},
            "Kimi Code request trace contains an unrecognized lifecycle record.",
        )
        if record_type != "metadata":
            _require(
                type(record.get("time")) is int and record["time"] >= 0,
                "Kimi Code lifecycle record timestamp is invalid.",
            )
        _require(
            not (
                record_type.startswith("llm.")
                and record_type not in {"llm.request", "llm.tools_snapshot"}
            ),
            "Kimi Code request trace contains unsafe LLM metadata.",
        )
        _require(
            not record_type.startswith("tool.") and not _contains_tool_activity(record),
            "Kimi Code request trace contains tool activity.",
        )
        _require(
            not _contains_nested_llm_metadata(record),
            "Kimi Code request trace contains nested LLM metadata.",
        )
        if record_type not in {"llm.request", "llm.tools_snapshot"}:
            _require(
                not _contains_unsafe_lifecycle_metadata(record),
                "Kimi Code request trace contains unsafe lifecycle metadata.",
            )
        if record_type == "tools.set_active_tools":
            _require(
                set(record) == {"type", "names", "time"} and record.get("names") == [],
                "Kimi Code activated tools in the request journal.",
            )
    metadata = [record for record in records if record.get("type") == "metadata"]
    _require(
        len(metadata) == 1
        and records[0] is metadata[0]
        and set(metadata[0]) == {"type", "protocol_version", "created_at"}
        and metadata[0].get("protocol_version") == "1.4"
        and type(metadata[0].get("created_at")) is int
        and metadata[0]["created_at"] >= 0,
        "Kimi Code request journal metadata is invalid.",
    )
    requests = [record for record in records if record.get("type") == "llm.request"]
    snapshots = [
        record for record in records if record.get("type") == "llm.tools_snapshot"
    ]
    _require(len(requests) == 1, "Kimi Code request trace is missing or ambiguous.")
    _require(len(snapshots) == 1, "Kimi Code tool trace is missing or ambiguous.")
    request = requests[0]
    snapshot = snapshots[0]
    request_keys = set(request)
    _require(
        _REQUEST_REQUIRED_KEYS
        <= request_keys
        <= _REQUEST_REQUIRED_KEYS | _REQUEST_OPTIONAL_KEYS,
        "Kimi Code request trace schema drifted.",
    )
    _require(
        set(snapshot) == {"type", "hash", "tools", "time"},
        "Kimi Code tool trace schema drifted.",
    )
    for record in (request, snapshot):
        _require(
            type(record.get("time")) is int and record["time"] >= 0,
            "Kimi Code request trace timestamp is invalid.",
        )
    _require(request.get("kind") == "loop", "Kimi Code used an unsealed request kind.")
    _require(
        request.get("provider") == KIMI_TRACE_PROVIDER,
        "Kimi Code request provider drifted.",
    )
    _require(request.get("model") == KIMI_MODEL, "Kimi Code request model drifted.")
    _require(
        request.get("modelAlias") == KIMI_MODEL_ALIAS,
        "Kimi Code request alias drifted.",
    )
    _require(
        request.get("thinkingEffort") == KIMI_EFFORT,
        "Kimi Code reasoning effort drifted.",
    )
    _require(
        type(request.get("maxTokens")) is int and request["maxTokens"] == 32768,
        "Kimi Code completion budget drifted.",
    )
    _require(request.get("toolSelect") is False, "Kimi Code enabled tool selection.")
    _require(
        isinstance(request.get("systemPromptHash"), str)
        and bool(request["systemPromptHash"]),
        "Kimi Code system prompt trace is invalid.",
    )
    _require(
        type(request.get("messageCount")) is int and request["messageCount"] == 1,
        "Kimi Code message count trace is invalid.",
    )
    _require(
        request.get("turnStep") == "0.1",
        "Kimi Code turn and step trace drifted.",
    )
    for key in ("thinkingKeep", "systemPrompt"):
        _require(
            key not in request or isinstance(request[key], str),
            "Kimi Code request trace has an invalid optional field.",
        )
    for key in ("temperature", "topP"):
        _require(
            key not in request
            or (type(request[key]) in {int, float} and math.isfinite(request[key])),
            "Kimi Code request trace has an invalid optional field.",
        )
    _require(
        "betaApi" not in request or type(request["betaApi"]) is bool,
        "Kimi Code request trace has an invalid optional field.",
    )
    _require(
        "projection" not in request
        or request["projection"] in {"strict", "media-degraded", "media-stripped"},
        "Kimi Code request trace has an invalid optional field.",
    )
    tools_hash = request.get("toolsHash")
    _require(
        isinstance(tools_hash, str)
        and bool(tools_hash)
        and snapshot.get("hash") == tools_hash
        and snapshot.get("tools") == [],
        "Kimi Code sent a non-empty or mismatched tool table.",
    )
    return {
        "provider": KIMI_PROVIDER,
        "protocol": KIMI_PROTOCOL,
        "request_provider": KIMI_TRACE_PROVIDER,
        "model": KIMI_MODEL,
        "model_alias": KIMI_MODEL_ALIAS,
        "effort": KIMI_EFFORT,
        "tools": "none",
    }


def _contains_tool_activity(value: Any) -> bool:
    if isinstance(value, list):
        return any(_contains_tool_activity(item) for item in value)
    if type(value) is not dict:
        return False
    role = value.get("role")
    record_type = value.get("type")
    if role == "tool":
        return True
    if isinstance(record_type, str) and (
        record_type.startswith("tool.")
        or record_type in {"tool_call", "tool_call_part", "tool_result", "tool_use"}
    ):
        return True
    for key in ("toolCalls", "tool_calls"):
        if key in value and value[key] not in (None, [], {}):
            return True
    return any(_contains_tool_activity(item) for item in value.values())


def _contains_nested_llm_metadata(value: Any, *, root: bool = True) -> bool:
    if isinstance(value, list):
        return any(_contains_nested_llm_metadata(item, root=False) for item in value)
    if type(value) is not dict:
        return False
    record_type = value.get("type")
    if not root and isinstance(record_type, str) and record_type.startswith("llm."):
        return True
    return any(
        _contains_nested_llm_metadata(item, root=False) for item in value.values()
    )


def _contains_unsafe_lifecycle_metadata(value: Any, *, root: bool = True) -> bool:
    if isinstance(value, list):
        return any(
            _contains_unsafe_lifecycle_metadata(item, root=False) for item in value
        )
    if type(value) is not dict:
        return False
    record_type = value.get("type")
    if (
        not root
        and isinstance(record_type, str)
        and any(
            marker in record_type.lower()
            for marker in ("retry", "compaction", "provider", "llm", "tool")
        )
    ):
        return True
    for key, item in value.items():
        normalized = key.replace("_", "").lower()
        if normalized in {
            "attempt",
            "compaction",
            "droppedcount",
            "llm",
            "llmrequest",
            "provider",
            "retry",
            "retries",
        }:
            return True
        if normalized == "tools" and item not in (None, [], {}):
            return True
        if _contains_unsafe_lifecycle_metadata(item, root=False):
            return True
    return False


def invoke(packet: str) -> dict[str, Any]:
    """Produce one design handoff through the exact audited Kimi K3 CLI route."""

    _require(
        isinstance(packet, str) and bool(packet.strip()), "The design packet is empty."
    )
    try:
        packet_bytes = packet.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise KimiDesignerError("The design packet is not valid UTF-8.") from exc
    _require(
        len(packet_bytes) <= MAX_PACKET_BYTES,
        f"The design packet exceeds the {MAX_PACKET_BYTES}-byte limit.",
    )
    _require(b"\x00" not in packet_bytes, "The design packet contains a NUL byte.")
    executable, source_home = resolve_kimi()
    _attest_rename_exchange(source_home / "credentials")
    source = _source_state(source_home)
    handoff: str
    trace: dict[str, str]
    try:
        with (
            _open_credential(
                source_home / "credentials" / "kimi-code.json",
                writable=True,
                expected_directory_identity=source.credentials_dir,
            ) as credential,
            _open_sealed_input(
                _SEALED_CONFIG.encode("utf-8"), name="codex-kimi-config"
            ) as sealed_config,
            _open_sealed_input(
                _AGENT_FILE.encode("utf-8"), name="codex-kimi-designer-agent"
            ) as sealed_agent,
            _open_volatile_state_directory() as root,
        ):
            source_credential = _read_descriptor(
                credential.source_descriptor,
                limit=MAX_CREDENTIAL_BYTES,
                detail="Kimi Code OAuth credentials changed during use.",
            )
            isolated_kimi_home = root / "kimi-home"
            isolated_os_home = root / "os-home"
            workspace = root / "workspace"
            for item in (isolated_kimi_home, isolated_os_home, workspace):
                item.mkdir(mode=0o700)
            (isolated_os_home / "tmp").mkdir(mode=0o700)
            _prepare_isolated_home(credential, sealed_config, isolated_kimi_home)
            env = _minimal_environment(
                isolated_home=isolated_os_home,
                isolated_kimi_home=isolated_kimi_home,
                model_call=True,
            )
            with (
                _open_empty_directory(root, name="skills") as sealed_skills,
                _open_executable(executable) as sealed_executable,
            ):
                control_descriptors = (
                    sealed_config.descriptor,
                    sealed_agent.descriptor,
                    sealed_skills.descriptor,
                )
                _attest_cli(
                    sealed_executable,
                    credential=credential,
                    env=env,
                    workspace=workspace,
                    control_descriptors=control_descriptors,
                )
                _provider_status(
                    sealed_executable,
                    credential=credential,
                    env=env,
                    isolated_home=isolated_kimi_home,
                    workspace=workspace,
                    sealed_config=sealed_config,
                )
                command = [
                    str(executable),
                    "--model",
                    KIMI_MODEL_ALIAS,
                    "--prompt",
                    packet,
                    "--output-format",
                    "stream-json",
                    "--skills-dir",
                    sealed_skills.projected_path,
                    "--agent-file",
                    sealed_agent.projected_path,
                ]
                _verify_empty_directory(workspace)
                _verify_live_credential_source(credential)
                try:
                    returncode, stdout, stderr = _run_kimi(
                        command,
                        executable=sealed_executable,
                        credential=credential,
                        env=env,
                        cwd=workspace,
                        control_descriptors=control_descriptors,
                    )
                finally:
                    _verify_empty_directory(workspace)
                _decode_bounded(stderr, limit=MAX_STDERR_BYTES, label="error output")
                if returncode != 0:
                    raise KimiDesignerError(
                        f"Kimi K3 design handoff exited with {returncode}; output withheld."
                    )
                handoff = _parse_stream(stdout)
                trace = _attest_request_trace(isolated_kimi_home)
                _verify_isolated_config(
                    isolated_kimi_home,
                    sealed_config=sealed_config,
                )
                refreshed_credential = _collect_isolated_credential(
                    isolated_kimi_home,
                    credential=credential,
                    allow_materialized=True,
                )
                _reject_credential_disclosure(
                    handoff, source_credential, refreshed_credential
                )
                _commit_credential(credential, refreshed_credential)
    finally:
        _verify_source_state(source_home, source)
    return {
        "provider": KIMI_PROVIDER,
        "model": KIMI_MODEL,
        "model_alias": KIMI_MODEL_ALIAS,
        "effort": KIMI_EFFORT,
        "seat": "designer",
        "operation": "design_handoff",
        "auth_method": "first_party_oauth",
        "design_handoff": handoff,
        "route_attestation": trace,
        "runtime_identity": "request_route_attestation",
        "runtime_model_confirmed": False,
        "session_persisted": False,
    }


def _read_packet(
    *,
    descriptor: int | None = None,
    timeout: float = PACKET_READ_TIMEOUT_SECONDS,
) -> str:
    _require(
        fcntl is not None and hasattr(select, "poll"),
        "The sealed Kimi Code adapter currently requires Linux stdin polling.",
    )
    if descriptor is None:
        try:
            descriptor = sys.stdin.buffer.fileno()
        except (AttributeError, OSError, ValueError) as exc:
            raise KimiDesignerError(
                "The design packet input descriptor is unavailable."
            ) from exc
    _require(timeout > 0, "The design packet input deadline is invalid.")
    try:
        original_flags = fcntl.fcntl(descriptor, fcntl.F_GETFL)
        fcntl.fcntl(descriptor, fcntl.F_SETFL, original_flags | os.O_NONBLOCK)
    except OSError as exc:
        raise KimiDesignerError(
            "The design packet input descriptor could not be bounded."
        ) from exc

    chunks: list[bytes] = []
    size = 0
    deadline = time.monotonic() + timeout
    poller = select.poll()
    poller.register(
        descriptor,
        select.POLLIN | select.POLLHUP | select.POLLERR | select.POLLNVAL,
    )
    try:
        while True:
            remaining = deadline - time.monotonic()
            _require(
                remaining > 0,
                "The design packet timed out while waiting for end-of-input.",
            )
            try:
                events = poller.poll(max(1, math.ceil(remaining * 1000)))
            except InterruptedError:
                continue
            if not events:
                continue
            _require(
                not any(mask & select.POLLNVAL for _, mask in events),
                "The design packet input descriptor became invalid.",
            )
            try:
                chunk = os.read(
                    descriptor,
                    min(_PIPE_CHUNK_BYTES, MAX_PACKET_BYTES + 1 - size),
                )
            except BlockingIOError:
                continue
            except OSError as exc:
                raise KimiDesignerError(
                    "The design packet could not be read safely."
                ) from exc
            if not chunk:
                break
            size += len(chunk)
            _require(
                size <= MAX_PACKET_BYTES,
                "The design packet exceeds its sealed limit.",
            )
            chunks.append(chunk)
    finally:
        try:
            fcntl.fcntl(descriptor, fcntl.F_SETFL, original_flags)
        except OSError:
            pass

    raw = b"".join(chunks)
    try:
        return raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise KimiDesignerError("The design packet is not valid UTF-8.") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("status", "invoke"))
    args = parser.parse_args(argv)
    try:
        result = status() if args.command == "status" else invoke(_read_packet())
    except KimiDesignerError as exc:
        print(f"Kimi K3 CLI adapter unavailable: {exc}", file=sys.stderr)
        return 1
    except Exception:  # noqa: BLE001 - redact every unexpected adapter failure
        print(
            "Kimi K3 CLI adapter unavailable: unexpected sealed adapter failure.",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(result, sort_keys=True, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
