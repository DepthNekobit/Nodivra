"""Adaptive concurrency throttling for network-attached scan roots.

Local NTFS scanning uses a fixed, pre-tuned worker count (`Q-19`/`REV-39`).
Network shares have no such calibration: the target ranges from a modestly
refreshed Windows Server share to a five-to-ten-year-old consumer NAS,
sometimes behind a plain (non-switched) hub on a 100BASE link. A fixed
worker count picked without measuring the real target is either too timid
everywhere or risks overloading the weakest one. Each network target
instead gets its own :class:`AdaptiveGate`: start at the floor, ramp up
additively while recent per-entry latency stays close to the established
baseline, and cut back multiplicatively at the first sign of trouble (a
slow reply or an I/O error). This mirrors TCP's AIMD congestion control and
needs no prior knowledge of the target's real capacity (see `D-48`).

A read that never returns keeps its permit forever (Python cannot interrupt a
thread blocked in the filesystem).  With the limit at its floor that closes the
gate for every later caller of the same host, and callers that wait without
being cancelled would otherwise wait for good (`Q-38`).  When *every* current
holder has been silent for `GATE_STALL_SEC`, `acquire` therefore raises
:class:`GateUnresponsiveError` instead of waiting, so callers can record the
host as unreadable.  This never raises the limit or hands out an extra permit
(`D-48`, `D-58`); a holder that finally returns restores normal admission.  A
long but healthy read (hashing a huge file) reports progress through
:func:`heartbeat` so it is not mistaken for a stall.
"""

from __future__ import annotations

import ntpath
import statistics
import sys
import threading
import time
from collections import deque
from collections.abc import Callable

# Conservative on purpose: the weakest known target is an old NAS, possibly
# behind a shared-medium hub. See D-48 for the reasoning.
FLOOR = 1
CEILING = 8
WINDOW_SIZE = 20
LATENCY_THRESHOLD_MULTIPLIER = 2.5
RAMP_STEP = 1
BACKOFF_DIVISOR = 2
COOLDOWN_SECONDS = 5.0
ACQUIRE_POLL_INTERVAL_SECONDS = 0.2
# Same horizon as the extraction stall timeout (`indexer.EXTRACT_STUCK_SEC`).
GATE_STALL_SEC = 120.0


class GateUnresponsiveError(RuntimeError):
    """Every permit holder of this host has been silent for `GATE_STALL_SEC`.

    Distinct from a cancelled wait (``acquire`` returning ``False``): callers
    must record the work as failed, not silently drop it.
    """


# The gate whose permit the current thread holds, so code far from the gate
# (a hashing loop) can report progress without being handed the gate.
_current = threading.local()


def heartbeat() -> None:
    """Tell the gate this thread holds that its read is still making progress."""
    gate = getattr(_current, "gate", None)
    if gate is not None:
        gate.touch()


class AdaptiveGate:
    """Per-target-host admission gate with AIMD-style concurrency control.

    Thread-safe. ``acquire``/``release`` bound how many callers may hold a
    permit at once; ``record_success``/``record_error`` feed the health
    signal that raises or lowers that bound over time.
    """

    def __init__(
        self,
        *,
        floor: int = FLOOR,
        ceiling: int = CEILING,
        window_size: int = WINDOW_SIZE,
        latency_threshold_multiplier: float = LATENCY_THRESHOLD_MULTIPLIER,
        ramp_step: int = RAMP_STEP,
        backoff_divisor: int = BACKOFF_DIVISOR,
        cooldown_seconds: float = COOLDOWN_SECONDS,
        stall_seconds: float = GATE_STALL_SEC,
        now: Callable[[], float] = time.monotonic,
    ) -> None:
        if floor < 1:
            raise ValueError("floor must be >= 1")
        if ceiling < floor:
            raise ValueError("ceiling must be >= floor")
        self._floor = floor
        self._ceiling = ceiling
        self._window_size = window_size
        self._latency_threshold_multiplier = latency_threshold_multiplier
        self._ramp_step = ramp_step
        self._backoff_divisor = max(2, backoff_divisor)
        self._cooldown_seconds = cooldown_seconds
        self._stall_seconds = stall_seconds
        self._now = now

        self._condition = threading.Condition()
        self._limit = floor
        self._in_flight = 0
        # [thread id, time of the last sign of life] for every permit in use.
        self._holders: list[list[float]] = []
        self._latencies: deque[float] = deque(maxlen=window_size)
        self._last_backoff_at = float("-inf")
        # Ramping requires a full window of *fresh* evidence since the last
        # change, not just a full window overall -- otherwise every healthy
        # call after the first full window would ramp again immediately,
        # which is far more aggressive than intended.
        self._samples_since_limit_change = 0

    def acquire(
        self,
        *,
        should_stop: Callable[[], bool] | None = None,
        poll_interval: float = ACQUIRE_POLL_INTERVAL_SECONDS,
    ) -> bool:
        """Block until a permit is available; returns ``True`` once held.

        Python cannot forcibly interrupt a thread blocked inside a real
        filesystem/network call, so a single stalled holder can occupy the
        last permit indefinitely. Without ``should_stop``, every other
        waiter would then block forever too -- and, transitively, never
        release the process-wide scan-thread capacity it holds, starving
        unrelated local scans as well. Passing ``should_stop`` bounds each
        wait to ``poll_interval`` and rechecks it, so a cancelled scan's
        waiters give up (returning ``False``, without a permit) instead of
        waiting on a holder that may never come back.

        Cancellation is not the only way a holder can fail to come back: when
        every holder has been silent for ``stall_seconds`` the wait ends with
        :class:`GateUnresponsiveError` (see the module docstring).
        """
        with self._condition:
            while True:
                if should_stop is not None and should_stop():
                    return False
                if self._in_flight < self._limit:
                    self._in_flight += 1
                    self._holders.append([threading.get_ident(), self._now()])
                    _current.gate = self
                    return True
                if self._all_holders_stalled_locked():
                    raise GateUnresponsiveError(
                        f"no permit holder responded for {self._stall_seconds:.0f}s"
                    )
                self._condition.wait(timeout=poll_interval)

    def release(self) -> None:
        with self._condition:
            self._in_flight -= 1
            ident = threading.get_ident()
            for index, holder in enumerate(self._holders):
                if holder[0] == ident:
                    del self._holders[index]
                    break
            else:
                if self._holders:
                    del self._holders[0]  # released from another thread: drop the oldest
            if getattr(_current, "gate", None) is self and not any(
                holder[0] == ident for holder in self._holders
            ):
                _current.gate = None
            self._condition.notify()

    def touch(self) -> None:
        """Record a sign of life for the permit(s) this thread holds."""
        with self._condition:
            ident = threading.get_ident()
            now = self._now()
            for holder in self._holders:
                if holder[0] == ident:
                    holder[1] = now

    def _all_holders_stalled_locked(self) -> bool:
        if not self._holders:
            return False
        now = self._now()
        return all(now - holder[1] >= self._stall_seconds for holder in self._holders)

    def record_success(self, elapsed: float) -> None:
        """Report a completed call's latency and adjust the limit."""
        with self._condition:
            baseline = self._baseline_locked()
            if baseline is not None and elapsed > baseline * self._latency_threshold_multiplier:
                self._backoff_locked()
                return
            self._latencies.append(elapsed)
            self._samples_since_limit_change += 1
            if self._can_ramp_locked():
                self._ramp_up_locked()

    def record_error(self) -> None:
        """Report a failed call. Always backs off, regardless of latency."""
        with self._condition:
            self._backoff_locked()

    @property
    def current_limit(self) -> int:
        with self._condition:
            return self._limit

    def _baseline_locked(self) -> float | None:
        if len(self._latencies) < self._window_size:
            return None
        return statistics.median(self._latencies)

    def _can_ramp_locked(self) -> bool:
        if len(self._latencies) < self._window_size:
            return False
        if self._samples_since_limit_change < self._window_size:
            return False
        return self._now() - self._last_backoff_at >= self._cooldown_seconds

    def _ramp_up_locked(self) -> None:
        if self._limit >= self._ceiling:
            return
        self._limit = min(self._ceiling, self._limit + self._ramp_step)
        self._samples_since_limit_change = 0
        self._condition.notify_all()

    def _backoff_locked(self) -> None:
        self._limit = max(self._floor, self._limit // self._backoff_divisor)
        self._last_backoff_at = self._now()
        # A stale baseline mixed with the sample that triggered this backoff
        # would otherwise keep tripping the same false alarm once the target
        # recovers; require a fresh full window before trusting it again.
        self._latencies.clear()
        self._samples_since_limit_change = 0
        self._condition.notify_all()


def _unc_server(path: str) -> str | None:
    """Return the lowercased server component of a UNC path, else ``None``."""
    if sys.platform != "win32" and path.startswith("//"):
        return None
    normalized = path.replace("/", "\\")
    extended_unc_prefix = "\\\\?\\UNC\\"
    if normalized.casefold().startswith(extended_unc_prefix.casefold()):
        normalized = "\\\\" + normalized[len(extended_unc_prefix):]
    elif normalized.startswith(("\\\\?\\", "\\\\.\\")):
        # Extended-length local paths (for example ``\\?\C:\\data``) and
        # device namespaces are not UNC roots.  Treating their first component
        # (usually ``?`` or ``.``) as a server both throttles local disks and
        # collapses unrelated targets into one gate.
        return None
    if not normalized.startswith("\\\\"):
        return None
    remainder = normalized[2:]
    if not remainder:
        return None
    server = remainder.split("\\", 1)[0]
    return server.casefold() if server else None


def _drive_from_path(path: str) -> str | None:
    """Return a Windows drive spelling even while tests run on another OS."""
    drive, _tail = ntpath.splitdrive(path.replace("/", "\\"))
    return drive if drive.endswith(":") else None


def _mapped_drive_remote_name(drive: str) -> str | None:
    """Return a mapped drive's UNC target when Windows can resolve it."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        # UNC targets are bounded well below this, while this buffer avoids a
        # second API call and still covers every valid Windows UNC path.
        remote_name = ctypes.create_unicode_buffer(32768)
        length = wintypes.DWORD(len(remote_name))
        no_error = 0
        result = ctypes.windll.mpr.WNetGetConnectionW(  # type: ignore[attr-defined]
            drive,
            remote_name,
            ctypes.byref(length),
        )
        return remote_name.value if result == no_error and remote_name.value else None
    except Exception:  # noqa: BLE001 - classification must never break a scan
        return None


def _mapped_drive_is_remote(path: str) -> bool:
    if sys.platform != "win32":
        return False
    drive = _drive_from_path(path)
    if drive is None:
        return False
    try:
        import ctypes

        drive_type_remote = 4  # DRIVE_REMOTE
        return ctypes.windll.kernel32.GetDriveTypeW(f"{drive}\\") == drive_type_remote  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - a misclassification must never crash a scan
        return False


def target_host_key(path: str) -> str | None:
    """Return a grouping key identifying the network host this path lives on.

    ``None`` means the path is local: callers should not throttle it. Roots
    on the same physical server share one key (and therefore one gate) when
    they resolve to UNC paths for the same server. A mapped drive that cannot
    be resolved keeps a per-drive fallback key. This remains a deliberately
    conservative approximation, not exact share-level deduplication.
    """
    server = _unc_server(path)
    if server is not None:
        return f"unc:{server}"
    drive = _drive_from_path(path)
    if drive is None:
        return None
    mapped_target = _mapped_drive_remote_name(drive)
    mapped_server = _unc_server(mapped_target) if mapped_target is not None else None
    if mapped_server is not None:
        return f"unc:{mapped_server}"
    if _mapped_drive_is_remote(path):
        return f"drive:{drive.casefold()}"
    return None


def location_key(path: str) -> str:
    """Server or drive named by the path's spelling alone (no OS call, so it never blocks)."""
    return _unc_server(path) or (_drive_from_path(path) or "").casefold()


def is_network_root(path: str) -> bool:
    return target_host_key(path) is not None


_gates: dict[str, AdaptiveGate] = {}
_gates_lock = threading.Lock()


def get_gate(path: str) -> AdaptiveGate | None:
    """Return the shared gate for ``path``'s target host, or ``None`` if local.

    Gates persist for the process lifetime: a target's learned safe limit
    carries over to the next scan instead of re-discovering it from the
    floor every time.
    """
    key = target_host_key(path)
    if key is None:
        return None
    with _gates_lock:
        gate = _gates.get(key)
        if gate is None:
            gate = AdaptiveGate()
            _gates[key] = gate
        return gate


def reset_gates() -> None:
    """Test-only: drop all learned gate state."""
    with _gates_lock:
        _gates.clear()
