"""PPK2 capture on top of ppk2-api, with sample-drop detection from the per-sample counter."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

import numpy as np

SAMPLE_RATE_HZ = 100_000
COUNTER_SHIFT, COUNTER_MASK = 18, 0x3F  # PPK2 sample word: bits 18..23 = rolling 6-bit counter


class PpkApi(Protocol):
    def get_modifiers(self) -> Any: ...
    def use_ampere_meter(self) -> None: ...
    def use_source_meter(self) -> None: ...
    def set_source_voltage(self, mv: int) -> None: ...
    def toggle_DUT_power(self, state: str) -> None: ...
    def start_measuring(self) -> None: ...
    def stop_measuring(self) -> None: ...
    def get_data(self) -> bytes: ...
    def get_samples(self, buf: bytes) -> tuple[list[float], Any]: ...


def open_api(port: str) -> PpkApi:
    from ppk2_api.ppk2_api import PPK2_API

    api: PpkApi = PPK2_API(port, timeout=1, write_timeout=1, exclusive=True)
    keep_dtr_on_close(api.ser.fileno())  # type: ignore[attr-defined]
    api.get_modifiers()
    return api


def keep_dtr_on_close(fd: int) -> None:
    """Clear HUPCL so closing the port leaves DTR asserted.

    The PPK2 firmware turns DUT power off when DTR drops, and Linux drops DTR on close when HUPCL is set (the
    default for a new ttyACM). Without this, `ppk power on` would cut the DK's supply again as soon as it exits,
    observed on hardware: J-Link connected only while a ppk process held the port open.
    """
    import termios

    attrs = termios.tcgetattr(fd)
    if attrs[2] & termios.HUPCL:
        attrs[2] &= ~termios.HUPCL
        termios.tcsetattr(fd, termios.TCSANOW, attrs)


@dataclass
class CounterTracker:
    """Counts samples lost between USB packets using the rolling counter in each 4-byte sample."""

    last: int | None = None
    dropped: int = 0
    remainder: bytes = b""
    gaps: list[tuple[int, int]] = field(default_factory=list)  # (sample position, missing count)
    seen: int = 0

    def feed(self, raw: bytes) -> list[int]:
        """Returns, per complete sample in `raw`, the number of samples missing before it."""
        buf = self.remainder + raw
        n = len(buf) // 4
        self.remainder = buf[n * 4 :]
        if n == 0:
            return []
        words = np.frombuffer(buf[: n * 4], dtype="<u4")
        cnt = ((words >> COUNTER_SHIFT) & COUNTER_MASK).astype(np.int64)
        prev = np.concatenate(([self.last if self.last is not None else (cnt[0] - 1) % 64], cnt[:-1]))
        missing = (cnt - prev - 1) % 64
        for i in np.nonzero(missing)[0]:
            self.gaps.append((self.seen + int(i), int(missing[i])))
        self.dropped += int(missing.sum())
        self.last = int(cnt[-1])
        self.seen += n
        return [int(x) for x in missing]


@dataclass
class Capture:
    current_ua: np.ndarray
    sample_index: np.ndarray  # position on the 100 kHz grid after settling, gaps included: t = index / rate
    duration_s: float  # sample timeline, not wall clock
    dropped: int
    mode: str
    vdd_mv: int
    started_at: float
    settle_s: float = 0.0
    wall_s: float = 0.0
    complete: bool = True  # False if the device stalled before `duration` worth of samples arrived


def capture(
    api: PpkApi,
    duration_s: float,
    mode: str,
    vdd_mv: int,
    source_mv: int | None = None,
    keep_power_on: bool = True,
    settle_s: float = 1.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    stall_timeout_s: float = 5.0,
) -> Capture:
    """Capture `duration_s` of samples, positioned on the sample timeline (from the rolling counter).

    Ampere mode: VDD only sets the logic reference; DUT power (pass-through) is switched on and left
    on afterwards, since the DUT may be powered through the PPK2. Source mode: sources source_mv.

    Settling: after start the PPK2 streams a constant bogus value for ~0.6 s (observed -0.784 µA,
    firmware shipped with ppk2-api 0.9.2). The first `settle_s` of the *stream* is discarded. Counting
    on the sample timeline matters: when a wall-clock timer expires, ~0.23 s of samples are still
    buffered in the serial pipeline, so a wall-clock settle would both shrink the margin and make the
    recorded duration disagree with the sample count.
    """
    if mode == "source":
        if source_mv is None:
            raise ValueError("source mode needs a voltage")
        api.use_source_meter()
        api.set_source_voltage(source_mv)
    else:
        api.use_ampere_meter()
        api.set_source_voltage(vdd_mv)
    api.toggle_DUT_power("ON")
    tracker = CounterTracker()
    settle_n = round(settle_s * SAMPLE_RATE_HZ)
    want = round(duration_s * SAMPLE_RATE_HZ)
    chunks: list[np.ndarray] = []
    idx_chunks: list[np.ndarray] = []
    stream = 0  # next stream position (samples, including lost ones)
    started = time.time()
    w0 = clock()
    deadline = w0 + settle_s + duration_s + stall_timeout_s
    api.start_measuring()
    try:
        while stream < settle_n + want and clock() < deadline:
            raw = api.get_data()
            if raw:
                missing = tracker.feed(raw)
                samples, _ = api.get_samples(raw)
                k = min(len(samples), len(missing))
                if k:
                    miss = np.asarray(missing[:k], dtype=np.int64)
                    pos = stream + np.arange(k, dtype=np.int64) + np.cumsum(miss)
                    stream = int(pos[-1]) + 1
                    keep = (pos >= settle_n) & (pos < settle_n + want)
                    if keep.any():
                        chunks.append(np.asarray(samples[:k], dtype=np.float32)[keep])
                        idx_chunks.append((pos[keep] - settle_n).astype(np.uint32))
            sleep(0.001)
    finally:
        api.stop_measuring()
        if not keep_power_on:
            api.toggle_DUT_power("OFF")
    cur = np.concatenate(chunks) if chunks else np.zeros(0, np.float32)
    ix = np.concatenate(idx_chunks) if idx_chunks else np.zeros(0, np.uint32)
    recorded = min(max(0, stream - settle_n), want)  # length of the recorded window on the timeline
    dropped = recorded - int(cur.size)  # exact: every window position without a sample was lost
    return Capture(
        cur,
        ix,
        recorded / SAMPLE_RATE_HZ,
        dropped,
        mode,
        vdd_mv,
        started,
        settle_s,
        float(clock() - w0),
        recorded >= want,
    )
