"""Cooperative cross-process semaphore for shared Ollama Cloud capacity.

Battle experiments are separate Python processes, so an in-process
``threading.Semaphore`` cannot prevent them from issuing overlapping Cloud
requests.  This module provides a capacity-one semaphore backed by POSIX
``fcntl.flock`` on a stable, environment-overridable file.

The semaphore is same-thread reentrant across separate context instances.
That allows a preview retry sequence to hold one outer lease while
``OllamaChatModel._generate`` acquires the same gate around each nested SDK
call.  Other threads and processes remain queued until the complete preview
sequence finishes.

Configuration:

``POKECHAMP_OLLAMA_ENDPOINT_MODE``
    Transport route. ``local_client`` pins ``http://127.0.0.1:11434``;
    ``direct_api`` pins ``https://ollama.com``; ``auto`` chooses direct only
    when ``OLLAMA_API_KEY`` is present. The registered AgenticSTS pilot pins
    ``local_client`` and removes ``OLLAMA_API_KEY``.
``POKECHAMP_OLLAMA_CLOUD_LOCK_PATH``
    Lock file path. Defaults to ``/tmp/pokechamp-ollama-cloud-<uid>.lock``.
``POKECHAMP_OLLAMA_CLOUD_LOCK_TIMEOUT_SECONDS``
    Maximum queue wait. Defaults to 3600 seconds.
``POKECHAMP_OLLAMA_CLOUD_REQUEST_TIMEOUT_SECONDS``
    Per-request HTTP timeout. Defaults to 600 seconds.
``POKECHAMP_OLLAMA_CLOUD_MAX_EMPTY_RETRIES``
    Preview-only additional empty-response attempts. Defaults to 3.
``POKECHAMP_OLLAMA_CLOUD_RETRY_BASE_DELAY_SECONDS``
    Preview backoff base; delay doubles per retry. Defaults to 1 second.

This is a cooperative gate: already-running processes and external Ollama CLI
sessions must be restarted or separately wrapped to participate.
"""

from __future__ import annotations

import fcntl
import os
import stat
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


DEFAULT_LOCK_PATH = f"/tmp/pokechamp-ollama-cloud-{os.getuid()}.lock"
DEFAULT_LOCK_TIMEOUT_SECONDS = 3600.0
DEFAULT_REQUEST_TIMEOUT_SECONDS = 600.0
DEFAULT_MAX_EMPTY_RETRIES = 3
DEFAULT_RETRY_BASE_DELAY_SECONDS = 1.0
OLLAMA_LOCAL_CLIENT_HOST = "http://127.0.0.1:11434"
OLLAMA_DIRECT_API_HOST = "https://ollama.com"
OLLAMA_ENDPOINT_MODE_ENV = "POKECHAMP_OLLAMA_ENDPOINT_MODE"
OLLAMA_ENDPOINT_MODES = frozenset({"auto", "local_client", "direct_api"})

_PROCESS_LOCK = threading.RLock()
_THREAD_STATE = threading.local()


class OllamaCloudSemaphoreTimeout(TimeoutError):
    """Raised when the shared Cloud slot cannot be acquired in time."""


@dataclass
class OllamaCloudLease:
    """Observability for one semaphore acquisition."""

    enabled: bool
    acquired: bool = False
    reentrant: bool = False
    wait_seconds: float = 0.0
    hold_seconds: float = 0.0
    lock_path: Optional[str] = None
    timeout_seconds: Optional[float] = None


def _reset_after_fork() -> None:
    """Discard inherited thread ownership in a forked child."""
    global _PROCESS_LOCK, _THREAD_STATE
    inherited = getattr(_THREAD_STATE, "states", {})
    for state in inherited.values():
        try:
            os.close(state["fd"])
        except (KeyError, OSError):
            pass
    _PROCESS_LOCK = threading.RLock()
    _THREAD_STATE = threading.local()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_after_fork)


def _parse_float_env(name: str, default: float, minimum: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return max(minimum, value)


def _parse_int_env(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return min(maximum, max(minimum, value))


def cloud_lock_path() -> str:
    """Return the shared semaphore path."""
    return os.getenv("POKECHAMP_OLLAMA_CLOUD_LOCK_PATH", DEFAULT_LOCK_PATH)


def cloud_lock_timeout_seconds() -> float:
    """Return the maximum semaphore queue wait."""
    return _parse_float_env(
        "POKECHAMP_OLLAMA_CLOUD_LOCK_TIMEOUT_SECONDS",
        DEFAULT_LOCK_TIMEOUT_SECONDS,
        0.1,
    )


def cloud_request_timeout_seconds() -> float:
    """Return the maximum duration of one Cloud HTTP request."""
    return _parse_float_env(
        "POKECHAMP_OLLAMA_CLOUD_REQUEST_TIMEOUT_SECONDS",
        DEFAULT_REQUEST_TIMEOUT_SECONDS,
        1.0,
    )


def cloud_max_empty_retries() -> int:
    """Return the number of additional preview attempts after an empty one."""
    return _parse_int_env(
        "POKECHAMP_OLLAMA_CLOUD_MAX_EMPTY_RETRIES",
        DEFAULT_MAX_EMPTY_RETRIES,
        1,
        20,
    )


def cloud_retry_delay_seconds(retry_number: int) -> float:
    """Return exponential preview backoff for a one-based retry number."""
    base = _parse_float_env(
        "POKECHAMP_OLLAMA_CLOUD_RETRY_BASE_DELAY_SECONDS",
        DEFAULT_RETRY_BASE_DELAY_SECONDS,
        0.0,
    )
    exponent = max(0, retry_number - 1)
    return min(60.0, base * (2**exponent))


def ollama_endpoint_mode() -> str:
    """Resolve the Ollama transport route without inspecting the model tag."""

    configured = os.getenv(OLLAMA_ENDPOINT_MODE_ENV, "auto").strip().lower() or "auto"
    if configured not in OLLAMA_ENDPOINT_MODES:
        raise ValueError(
            f"{OLLAMA_ENDPOINT_MODE_ENV} must be one of "
            f"{sorted(OLLAMA_ENDPOINT_MODES)}, got {configured!r}"
        )
    if configured == "auto":
        return "direct_api" if os.getenv("OLLAMA_API_KEY", "") else "local_client"
    return configured


def is_ollama_cloud_target(target: str) -> bool:
    """Detect direct Cloud routing or a local-daemon Cloud model tag."""
    raw = str(target or "").strip()
    if raw.startswith("ollama:"):
        model = raw.removeprefix("ollama:")
    else:
        model = raw
    if not model:
        return False
    if ollama_endpoint_mode() == "direct_api":
        return True
    tag = model.lower().rsplit(":", 1)[-1]
    return tag == "cloud" or tag.endswith("-cloud")


def ollama_provider_model(target: str) -> str:
    """Return the model identifier expected by the selected Ollama endpoint.

    Local Ollama uses proxy tags such as ``glm-5.1:cloud`` or
    ``gpt-oss:120b-cloud``.  The direct ``https://ollama.com`` API exposes the
    same models without the trailing cloud marker.  Preserve the local tag
    when no API key is configured and strip only that marker for direct Cloud
    calls.
    """

    raw = str(target or "").strip()
    model = raw.removeprefix("ollama:")
    if ollama_endpoint_mode() != "direct_api":
        return model
    if model.endswith(":cloud"):
        model = model[: -len(":cloud")]
    elif model.endswith("-cloud"):
        model = model[: -len("-cloud")]
    return model


def _thread_states() -> dict:
    states = getattr(_THREAD_STATE, "states", None)
    if states is None:
        states = {}
        _THREAD_STATE.states = states
    return states


class OllamaCloudSemaphore:
    """Capacity-one Cloud gate, reentrant through separate gate instances."""

    def __init__(
        self,
        target: str,
        *,
        label: str = "ollama",
        lock_path: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
    ) -> None:
        enabled = is_ollama_cloud_target(target)
        path = lock_path or cloud_lock_path()
        timeout = (
            cloud_lock_timeout_seconds()
            if timeout_seconds is None
            else max(0.1, float(timeout_seconds))
        )
        self.label = label
        self.lease = OllamaCloudLease(
            enabled=enabled,
            lock_path=path if enabled else None,
            timeout_seconds=timeout if enabled else None,
        )
        self._process_lock_acquired = False
        self._entered = False
        self._hold_started = 0.0

    def __enter__(self) -> OllamaCloudLease:
        if self._entered:
            raise RuntimeError(
                "reuse of the same OllamaCloudSemaphore context is not supported; "
                "create a nested gate instance"
            )
        if not self.lease.enabled:
            return self.lease

        started = time.monotonic()
        timeout = self.lease.timeout_seconds or DEFAULT_LOCK_TIMEOUT_SECONDS
        if not _PROCESS_LOCK.acquire(timeout=timeout):
            self.lease.wait_seconds = time.monotonic() - started
            raise OllamaCloudSemaphoreTimeout(
                f"timed out waiting {timeout:.1f}s for process Cloud slot"
            )
        self._process_lock_acquired = True

        path = str(self.lease.lock_path)
        states = _thread_states()
        existing = states.get(path)
        if existing is not None:
            existing["depth"] += 1
            self.lease.acquired = True
            self.lease.reentrant = True
            self.lease.wait_seconds = time.monotonic() - started
            self._hold_started = time.monotonic()
            self._entered = True
            return self.lease

        deadline = started + timeout
        fd: Optional[int] = None
        try:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            flags = os.O_CREAT | os.O_RDWR
            flags |= getattr(os, "O_CLOEXEC", 0)
            flags |= getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(path, flags, 0o600)
            file_stat = os.fstat(fd)
            if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_uid != os.getuid():
                raise PermissionError(f"unsafe Ollama Cloud lock file: {path}")
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        self.lease.wait_seconds = time.monotonic() - started
                        raise OllamaCloudSemaphoreTimeout(
                            f"timed out waiting {timeout:.1f}s for {path}"
                        )
                    time.sleep(min(0.1, remaining))

            states[path] = {"depth": 1, "fd": fd}
            self.lease.acquired = True
            self.lease.wait_seconds = time.monotonic() - started
            self._hold_started = time.monotonic()
            self._entered = True
            try:
                owner = (
                    f"pid={os.getpid()} label={self.label} "
                    f"acquired={time.time():.6f}\n"
                ).encode("utf-8")
                os.ftruncate(fd, 0)
                os.write(fd, owner)
            except OSError:
                pass
            return self.lease
        except BaseException:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            _PROCESS_LOCK.release()
            self._process_lock_acquired = False
            raise

    def __exit__(self, *exc) -> None:
        if not self.lease.enabled or not self._entered:
            return

        self.lease.hold_seconds = max(0.0, time.monotonic() - self._hold_started)
        path = str(self.lease.lock_path)
        try:
            states = _thread_states()
            state = states.get(path)
            if state is not None:
                state["depth"] -= 1
                if state["depth"] == 0:
                    fd = state["fd"]
                    try:
                        os.ftruncate(fd, 0)
                    except OSError:
                        pass
                    try:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    del states[path]
        finally:
            if self._process_lock_acquired:
                _PROCESS_LOCK.release()
                self._process_lock_acquired = False
            self._entered = False


def ollama_cloud_semaphore(
    target: str,
    *,
    label: str = "ollama",
    lock_path: Optional[str] = None,
    timeout_seconds: Optional[float] = None,
) -> OllamaCloudSemaphore:
    """Return a configured cooperative Cloud semaphore context manager."""
    return OllamaCloudSemaphore(
        target,
        label=label,
        lock_path=lock_path,
        timeout_seconds=timeout_seconds,
    )
