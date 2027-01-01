from __future__ import annotations

import contextlib
import errno
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Iterator, Optional

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

DEFAULT_LOCK_TIMEOUT = 10.0
_POLL_INTERVAL_SEC = 0.02

_THREAD_LOCAL = threading.local()
_FALLBACK_LOCKS_GUARD = threading.Lock()
_FALLBACK_LOCKS: dict[str, threading.Lock] = {}


class DeviceLockTimeoutError(RuntimeError):
    """Raised when another process or thread holds the write mutex for a device."""

    error_code = "device_busy"

    def __init__(self, serial: str, timeout: float, message: Optional[str] = None) -> None:
        self.serial = serial
        self.timeout = float(timeout)
        msg = message or (
            f"Device {serial!r} is busy (could not acquire write lock within {self.timeout:.2f}s). "
            "Wait for the concurrent mutating operation to finish or increase AAP_LOCK_TIMEOUT."
        )
        super().__init__(msg)


def _safe_serial(serial: Optional[str]) -> str:
    raw = (serial or "").strip() or "default"
    return re.sub(r"[^A-Za-z0-9_.-]", "_", raw)


def lock_file_path(serial: str) -> Path:
    lock_dir = Path(tempfile.gettempdir()) / "android-autopilot-locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    return lock_dir / f"{_safe_serial(serial)}.lock"


def clipboard_lock_file_path(serial: str) -> Path:
    lock_dir = Path(tempfile.gettempdir()) / "android-autopilot-locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    return lock_dir / f"{_safe_serial(serial)}-clipboard.lock"


def get_default_lock_timeout() -> float:
    raw = (os.environ.get("AAP_LOCK_TIMEOUT") or "").strip()
    if not raw:
        return DEFAULT_LOCK_TIMEOUT
    try:
        val = float(raw)
        if val > 0:
            return val
    except ValueError:
        pass
    return DEFAULT_LOCK_TIMEOUT


def _thread_counts() -> dict[str, int]:
    counts = getattr(_THREAD_LOCAL, "counts", None)
    if counts is None:
        counts = {}
        _THREAD_LOCAL.counts = counts
    return counts


def _thread_clipboard_counts() -> dict[str, int]:
    counts = getattr(_THREAD_LOCAL, "clipboard_counts", None)
    if counts is None:
        counts = {}
        _THREAD_LOCAL.clipboard_counts = counts
    return counts


def _get_fallback_lock(key: str) -> threading.Lock:
    with _FALLBACK_LOCKS_GUARD:
        lock = _FALLBACK_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _FALLBACK_LOCKS[key] = lock
        return lock


@contextlib.contextmanager
def device_write_lock(serial: Optional[str], timeout: Optional[float] = None) -> Iterator[None]:
    """Acquire a cross-process, same-thread re-entrant write mutex for a single device.

    Protects mutating UI actions (`click`, `swipe`, `type`, `key`, `open`, `scroll_to`)
    against concurrent overlapping writes from parallel sub-agents or processes while
    allowing nested same-thread calls (e.g. `type` -> `click`, `scroll_to` -> `swipe`,
    or `batch` steps) without deadlocking.
    """
    if not serial:
        yield
        return

    key = _safe_serial(serial)
    counts = _thread_counts()
    if counts.get(key, 0) > 0:
        counts[key] += 1
        try:
            yield
        finally:
            counts[key] -= 1
            if counts[key] <= 0:
                counts.pop(key, None)
        return

    eff_timeout = get_default_lock_timeout() if timeout is None else max(0.0, float(timeout))
    deadline = time.perf_counter() + eff_timeout

    if fcntl is not None:
        path = lock_file_path(serial)
        fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
        acquired = False
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                        raise
                    remaining = deadline - time.perf_counter()
                    if remaining <= 0:
                        raise DeviceLockTimeoutError(serial, eff_timeout) from None
                    time.sleep(min(_POLL_INTERVAL_SEC, remaining))

            counts[key] = 1
            try:
                yield
            finally:
                counts[key] -= 1
                if counts[key] <= 0:
                    counts.pop(key, None)
        finally:
            if acquired:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass
    else:  # pragma: no cover - non-POSIX fallback
        fallback = _get_fallback_lock(key)
        if not fallback.acquire(timeout=eff_timeout):
            raise DeviceLockTimeoutError(serial, eff_timeout)
        counts[key] = 1
        try:
            yield
        finally:
            counts[key] -= 1
            if counts[key] <= 0:
                counts.pop(key, None)
            fallback.release()


@contextlib.contextmanager
def device_clipboard_lock(serial: Optional[str], timeout_s: float = 3.0) -> Iterator[None]:
    """Acquire a cross-process, same-thread re-entrant clipboard mutex for a single device.

    Serializes Android device clipboard writes/pastes (`set_clipboard_paste` and delayed
    clipboard restore timers) across concurrent sessions (`-S w1`, `-S w2`) so workers
    never overwrite each other's clipboard contents mid-paste.
    """
    if not serial:
        yield
        return

    key = _safe_serial(serial)
    counts = _thread_clipboard_counts()
    if counts.get(key, 0) > 0:
        counts[key] += 1
        try:
            yield
        finally:
            counts[key] -= 1
            if counts[key] <= 0:
                counts.pop(key, None)
        return

    eff_timeout = max(0.0, float(timeout_s))
    deadline = time.perf_counter() + eff_timeout

    if fcntl is not None:
        path = clipboard_lock_file_path(serial)
        fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
        acquired = False
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                        raise
                    remaining = deadline - time.perf_counter()
                    if remaining <= 0:
                        raise DeviceLockTimeoutError(
                            serial,
                            eff_timeout,
                            message=(
                                f"Device {serial!r} clipboard is busy "
                                f"(could not acquire clipboard lock within {eff_timeout:.2f}s)."
                            ),
                        ) from None
                    time.sleep(min(_POLL_INTERVAL_SEC, remaining))

            counts[key] = 1
            try:
                yield
            finally:
                counts[key] -= 1
                if counts[key] <= 0:
                    counts.pop(key, None)
        finally:
            if acquired:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass
    else:  # pragma: no cover - non-POSIX fallback
        fallback = _get_fallback_lock(f"clipboard:{key}")
        if not fallback.acquire(timeout=eff_timeout):
            raise DeviceLockTimeoutError(
                serial,
                eff_timeout,
                message=(
                    f"Device {serial!r} clipboard is busy "
                    f"(could not acquire clipboard lock within {eff_timeout:.2f}s)."
                ),
            )
        counts[key] = 1
        try:
            yield
        finally:
            counts[key] -= 1
            if counts[key] <= 0:
                counts.pop(key, None)
            fallback.release()
