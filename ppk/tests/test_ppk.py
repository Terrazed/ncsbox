from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from ncsbox_ppk import cli, policy, storage
from ncsbox_ppk.analysis import active_segments, analyze, auto_threshold, summarize
from ncsbox_ppk.capture import CounterTracker, capture


def words(counters: list[int], adc: int = 100) -> bytes:
    return np.array([(c % 64) << 18 | adc for c in counters], dtype="<u4").tobytes()


class FakePpk:
    """Emits `per_chunk` samples per get_data() with a rolling counter; can lose samples (skip_at)."""

    def __init__(self, skip_at: set[int] | None = None, ua: float = 5.0, per_chunk: int = 1000) -> None:
        self.per_chunk = per_chunk
        self.calls: list[tuple[str, Any]] = []
        self.counter = 0
        self.skip_at = skip_at or set()
        self.ua = ua
        self.chunks = 0

    def get_modifiers(self) -> None: ...
    def use_ampere_meter(self) -> None:
        self.calls.append(("ampere", None))

    def use_source_meter(self) -> None:
        self.calls.append(("source", None))

    def set_source_voltage(self, mv: int) -> None:
        self.calls.append(("voltage", mv))

    def toggle_DUT_power(self, state: str) -> None:
        self.calls.append(("power", state))

    def start_measuring(self) -> None:
        self.calls.append(("start", None))

    def stop_measuring(self) -> None:
        self.calls.append(("stop", None))

    def get_data(self) -> bytes:
        self.chunks += 1
        if self.chunks in self.skip_at:
            self.counter += 7  # 7 samples lost on the USB link
        c = list(range(self.counter, self.counter + self.per_chunk))
        self.counter += self.per_chunk
        return words(c)

    def get_samples(self, buf: bytes) -> tuple[list[float], Any]:
        return [self.ua] * (len(buf) // 4), None


class Clock:
    def __init__(self, step: float) -> None:
        self.t, self.step = 0.0, step

    def __call__(self) -> float:
        self.t += self.step
        return self.t


# ------------------------------------------------------------------------- counter / capture


def test_counter_tracker_detects_gaps_and_wraparound() -> None:
    t = CounterTracker()
    assert sum(t.feed(words(list(range(60, 70))))) == 0  # wraps 63 → 0 cleanly
    missing = t.feed(words([70, 71, 75, 76]))  # 72..74 lost
    assert missing == [0, 0, 3, 0] and t.dropped == 3 and t.gaps == [(12, 3)]


def test_counter_tracker_handles_split_words() -> None:
    t = CounterTracker()
    raw = words(list(range(10)))
    assert len(t.feed(raw[:7])) == 1 and len(t.feed(raw[7:])) == 9 and t.dropped == 0


def test_capture_discards_settling_by_sample_count() -> None:
    """Settling is counted on the sample timeline, so read latency can't leak bogus samples in."""
    api = FakePpk(per_chunk=1000)
    cap = capture(api, 0.05, "ampere", 1800, settle_s=0.03, clock=Clock(0.0001), sleep=lambda s: None)
    assert cap.current_ua.size == 5000 and cap.duration_s == 0.05 and cap.complete and cap.dropped == 0
    assert int(cap.sample_index[0]) == 0 and int(cap.sample_index[-1]) == 4999
    assert api.chunks == 8  # 3 chunks settle + 5 recorded


def test_capture_ampere_keeps_power_on_and_places_gaps() -> None:
    api = FakePpk(skip_at={3}, per_chunk=1000)
    cap = capture(api, 0.05, "ampere", 1800, settle_s=0, clock=Clock(0.0001), sleep=lambda s: None)
    assert api.calls[:3] == [("ampere", None), ("voltage", 1800), ("power", "ON")]
    assert ("power", "OFF") not in api.calls  # DUT may be powered through the PPK2: leave it on
    assert cap.dropped == 7 and cap.current_ua.size == cap.sample_index.size == 5000 - 7
    assert np.all(np.diff(cap.sample_index.astype(np.int64)) >= 1) and int(cap.sample_index[-1]) == 4999


def test_capture_stall_is_reported() -> None:
    class Stalls(FakePpk):
        def get_data(self) -> bytes:
            return super().get_data() if self.chunks < 2 else (self.__setattr__("chunks", self.chunks + 1) or b"")

    cap = capture(
        Stalls(per_chunk=1000),
        0.05,
        "ampere",
        1800,
        settle_s=0,
        clock=Clock(0.01),
        sleep=lambda s: None,
        stall_timeout_s=0.1,
    )
    assert not cap.complete and cap.current_ua.size == 2000 and cap.duration_s == 0.02


def test_capture_source_mode() -> None:
    api = FakePpk()
    capture(
        api,
        0.01,
        "source",
        1800,
        source_mv=1750,
        keep_power_on=False,
        settle_s=0,
        clock=Clock(0.0001),
        sleep=lambda s: None,
    )
    assert ("source", None) in api.calls and ("voltage", 1750) in api.calls and api.calls[-1] == ("power", "OFF")


# ------------------------------------------------------------------------- analysis


def synthetic(rate: int = 100_000, seconds: float = 2.0) -> np.ndarray:
    """3 µA sleep, a 2 ms 3 mA burst every 100 ms."""
    cur = np.full(int(rate * seconds), 3.0, np.float32)
    for start in range(0, cur.size, rate // 10):
        cur[start + 1000 : start + 1200] = 3000.0
    return cur


def test_summary_and_charge() -> None:
    s = summarize(np.full(100_000, 10.0, np.float32), 1.0, dropped=10)
    assert s["avg_ua"] == 10.0 and s["charge_uc"] == 10.0 and s["dropped_pct"] == pytest.approx(0.01, rel=1e-2)


def test_analyze_states_and_battery() -> None:
    a = analyze(synthetic(), battery_mah=230, voltage_mv=3000)
    assert a.threshold_auto and 3 < a.threshold_ua < 3000
    assert a.active_events == 20 and a.wakeups_per_s == 10.0
    assert a.mean_active_ms == pytest.approx(2.0, abs=0.01)
    assert a.sleep_ua == pytest.approx(3.0, abs=0.01)
    assert a.avg_ua == pytest.approx(3 * 0.98 + 3000 * 0.02, rel=1e-3)
    assert a.battery and a.battery["hours"] == pytest.approx(230_000 / a.avg_ua, rel=1e-3)
    assert {s.name for s in a.states} == {"active", "idle"}


def test_active_segments_merging() -> None:
    m = np.zeros(100, bool)
    m[10:20] = m[22:30] = m[60:61] = True
    assert active_segments(m, merge_gap=5, min_len=2) == [(10, 30)]
    assert auto_threshold(np.full(10, 0.0, np.float32)) == 1.0


# ------------------------------------------------------------------------- CLI with policy


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    pol = {
        "version": 1,
        "devices": {
            "C0B17C3EEC75": {
                "mode_policy": "ampere-only",
                "ampere_vdd_mv": 1800,
                "source": None,
                "power_off_on_detach": True,
                "linked_device": "001057700560",
                "measurement_setup": "nRF54L15 DK P6",
                "max_capture_duration_s": 5,
                "data_port": "/dev/ttyACM0",
                "link": "/dev/ppk/C0B17C3EEC75",
                "source_allowed": False,
            }
        },
    }
    p = tmp_path / "ppk-policy.json"
    p.write_text(json.dumps(pol))
    monkeypatch.setattr(policy, "POLICY_PATH", p)
    monkeypatch.setattr(storage, "MEAS_ROOT", tmp_path / "measurements")
    return p


def allow_source(p: Path) -> None:
    d = json.loads(p.read_text())
    d["devices"]["C0B17C3EEC75"].update(
        mode_policy="ampere+source",
        source={"voltage_min_mv": 1700, "voltage_max_mv": 1900, "voltage_mv": 1800, "wiring_confirmed": True},
    )
    p.write_text(json.dumps(d))


def run(
    argv: list[str], api: FakePpk | None = None, capsys: pytest.CaptureFixture[str] | None = None
) -> tuple[int, Any]:
    fake = api or FakePpk()
    rc = cli.main(argv, api_factory=lambda port: fake)
    out = capsys.readouterr().out if capsys else ""
    try:
        return rc, json.loads(out)
    except (json.JSONDecodeError, TypeError):
        return rc, out


def test_info_json(env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc, d = run(["--json", "info"], capsys=capsys)
    assert rc == 0 and d["source_allowed"] is False and d["port"] == "/dev/ttyACM0"  # link absent in test env
    assert d["measurement_setup"] == "nRF54L15 DK P6" and d["source_limits_mv"] is None


def test_measure_writes_dir(env: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    import ncsbox_ppk.capture as capmod

    clock = Clock(0.05)
    monkeypatch.setattr(capmod.time, "monotonic", clock)
    monkeypatch.setattr(capmod.time, "sleep", lambda s: None)
    rc, d = run(
        ["measure", "--duration", "1", "--settle-ms", "0", "--out", "base line", "--note", "logging off", "--json"],
        capsys=capsys,
    )
    assert rc == 0, d
    out = Path(d["dir"])
    assert out.name.endswith("-base-line") and {p.name for p in out.iterdir()} == {
        "raw.npz",
        "summary.json",
        "plot.png",
    }
    s = json.loads((out / "summary.json").read_text())
    assert s["mode"] == "ampere" and s["firmware_note"] == "logging off" and s["avg_ua"] == 5.0
    rc, a = run(["--json", "analyze", str(out), "--battery-mah", "230"], capsys=capsys)
    assert rc == 0 and a["battery"]["capacity_mah"] == 230 and (out / "analysis.json").exists()
    rc, e = run(["--json", "export-csv", str(out), "--decimate", "10"], capsys=capsys)
    assert rc == 0 and (out / "current.csv").read_text().startswith("time_s,current_ua\n")


def test_duration_limit_enforced(env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc, d = run(["--json", "measure", "--duration", "6"], capsys=capsys)
    assert rc == 3 and d["kind"] == "policy" and "(0, 5]" in d["error"]


def test_power_passthrough_allowed_in_ampere_only(
    env: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The DK measured in ampere mode is powered *through* the PPK2: `ppk power on` must work without source
    permission, and must force ampere mode so it can never source a voltage."""
    from ncsbox_ppk import state

    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "ppk-state.json")
    api = FakePpk()
    rc, d = run(["--json", "power", "on"], api, capsys)
    assert rc == 0 and d["mode"] == "ampere" and d["dut_power"] == "on"
    assert api.calls == [("ampere", None), ("voltage", 1800), ("power", "ON")]
    rc, d = run(["--json", "info"], capsys=capsys)
    assert d["last_state"]["dut_power"] == "on" and d["last_state"]["mode"] == "ampere"
    rc, _ = run(["--json", "power", "off"], api, capsys)
    assert rc == 0 and api.calls[-1] == ("power", "OFF")


def test_source_commands_refused_by_policy(env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    api = FakePpk()
    for argv in (
        ["power", "on", "--source-mv", "1800"],
        ["mode", "source", "--voltage", "1800"],
        ["measure", "--duration", "1", "--source-mv", "1800"],
    ):
        rc, d = run(["--json", *argv], api, capsys)
        assert rc == 3 and d["kind"] == "policy", argv
    assert api.calls == []  # nothing ever reached the device


def test_source_limits(env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    allow_source(env)
    api = FakePpk()
    rc, d = run(["--json", "mode", "source", "--voltage", "2000"], api, capsys)
    assert rc == 3 and "outside the configured limits 1700–1900" in d["error"] and api.calls == []
    rc, _ = run(["--json", "mode", "source", "--voltage", "1750"], api, capsys)
    assert rc == 0 and api.calls == [("source", None), ("voltage", 1750)]
    rc, _ = run(["--json", "power", "on", "--source-mv", "1750"], api, capsys)
    assert rc == 0 and api.calls[-3:] == [("source", None), ("voltage", 1750), ("power", "ON")]


def test_no_ppk_attached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(policy, "POLICY_PATH", tmp_path / "none.json")
    rc, d = run(["--json", "info"], capsys=capsys)
    assert rc == 3 and "No PPK2" in d["error"]


def test_keep_dtr_on_close_clears_hupcl() -> None:
    """The PPK2 cuts DUT power when DTR drops; a port closed with HUPCL set drops DTR (seen on hardware)."""
    import os
    import termios

    from ncsbox_ppk.capture import keep_dtr_on_close

    master, slave = os.openpty()
    try:
        attrs = termios.tcgetattr(slave)
        attrs[2] |= termios.HUPCL
        termios.tcsetattr(slave, termios.TCSANOW, attrs)
        keep_dtr_on_close(slave)
        assert not termios.tcgetattr(slave)[2] & termios.HUPCL
        keep_dtr_on_close(slave)  # idempotent
    finally:
        os.close(master)
        os.close(slave)
