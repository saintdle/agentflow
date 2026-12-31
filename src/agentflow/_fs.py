"""Shared stdlib filesystem, locking, TOML, and UTC timestamp utilities."""

from __future__ import annotations

from contextlib import contextmanager
import datetime as dt
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX systems
    msvcrt = None  # type: ignore[assignment]

try:
    import tomllib
except ImportError:  # pragma: no cover - Python 3.10 fallback
    import tomli as tomllib  # type: ignore[no-redef]


def utc_now() -> dt.datetime:
    """Return the current timezone-aware UTC timestamp."""
    return dt.datetime.now(dt.timezone.utc)


def utc_now_iso(*, timespec: str = "seconds") -> str:
    """Return the current UTC timestamp formatted as an ISO-8601 string."""
    return utc_now().isoformat(timespec=timespec)


def load_toml(path: Path) -> dict[str, Any]:
    """Read and parse a UTF-8 TOML file."""
    return tomllib.loads(path.read_text(encoding="utf-8"))


def _fsync_directory(directory: Path) -> None:
    try:
        dir_fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def atomic_write_text(
    path: Path,
    text: str,
    *,
    mode: int | None = None,
    fsync: bool = True,
    fsync_dir: bool = False,
) -> None:
    """Atomically write *text* to *path* using a unique sibling temporary file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp_path = Path(tmp_name)
    fd_owned = True
    try:
        if mode is not None and hasattr(os, "fchmod"):
            os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd_owned = False
            handle.write(text)
            handle.flush()
            if fsync:
                os.fsync(handle.fileno())
        if mode is not None and not hasattr(os, "fchmod"):
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
        if fsync_dir:
            _fsync_directory(path.parent)
    except BaseException:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_json(
    path: Path,
    value: Any,
    *,
    mode: int | None = None,
    indent: int | None = 2,
    compact: bool = False,
    fsync: bool = True,
    fsync_dir: bool = False,
) -> None:
    """Atomically serialize *value* as sorted UTF-8 JSON to *path*."""
    if compact:
        payload = json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n"
    else:
        payload = json.dumps(value, indent=indent, sort_keys=True) + "\n"
    atomic_write_text(path, payload, mode=mode, fsync=fsync, fsync_dir=fsync_dir)


@contextmanager
def file_lock(
    lock_path: Path,
    *,
    mode: int = 0o600,
    dir_mode: int | None = None,
) -> Iterator[None]:
    """Acquire an exclusive advisory cross-process file lock with atomic 0600 creation."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if dir_mode is not None:
        try:
            lock_path.parent.chmod(dir_mode)
        except OSError:
            pass
    flags = (
        os.O_CREAT
        | os.O_RDWR
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    fd = os.open(lock_path, flags, mode)
    locked = False
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, mode)
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
            locked = True
        elif msvcrt is not None:
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            locked = True
        yield
    finally:
        if locked:
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                elif msvcrt is not None:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        os.close(fd)


def append_private_line(path: Path, line: str, *, mode: int = 0o600) -> None:
    """Append one newline-terminated line to a 0600 file under an exclusive lock."""
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = (line if line.endswith("\n") else line + "\n").encode("utf-8")
    lock_path = path.with_name(f".{path.name}.lock")
    with file_lock(lock_path, mode=mode):
        flags = (
            os.O_CREAT
            | os.O_WRONLY
            | os.O_APPEND
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        fd = os.open(path, flags, mode)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, mode)
            os.write(fd, encoded)
        finally:
            os.close(fd)
