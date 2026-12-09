"""`ppk`: the only supported way for the agent to use a PPK2 inside an ncsbox sandbox."""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from . import state, storage
from .analysis import analyze, summarize
from .capture import PpkApi, capture, open_api
from .policy import PolicyError, PpkPolicy, load_policies, select

ApiFactory = Callable[[str], PpkApi]


def _out(args: argparse.Namespace, data: Any, text: str) -> None:
    print(json.dumps(data, indent=2, default=str) if args.json else text)


def cmd_list(args: argparse.Namespace, api: ApiFactory) -> int:
    pols = load_policies()
    data = [p.as_dict() for p in pols.values()]
    _out(
        args,
        data,
        "\n".join(f"{p.serial}  {p.mode_policy:<14} {p.port}  setup: {p.measurement_setup}" for p in pols.values())
        or "No PPK2 attached.",
    )
    return 0


def cmd_info(args: argparse.Namespace, api: ApiFactory) -> int:
    p = select(args.dev)
    d = p.as_dict()
    lines = [
        f"PPK2 {p.serial} on {p.port}",
        f"  policy:      {p.mode_policy}",
        f"  VDD ref:     {p.ampere_vdd_mv} mV",
        f"  max capture: {p.max_capture_duration_s} s",
        f"  linked DK:   {p.linked_device or '-'}",
    ]
    if p.source:
        lines.append(
            f"  source:      {p.source['voltage_min_mv']}–{p.source['voltage_max_mv']} mV "
            f"(configured {p.source['voltage_mv']} mV)"
        )
    lines.append(f"  setup:       {p.measurement_setup}")
    st = state.get(p.serial)
    d["last_state"] = st
    lines.append(
        "  last state:  "
        + (
            f"DUT power {st['dut_power']} ({st['mode']}, {st['when']})"
            if st
            else "unknown since attach (run `ppk power on` before using the DK)"
        )
    )
    _out(args, d, "\n".join(lines))
    return 0


def _measure(args: argparse.Namespace, api_f: ApiFactory, p: PpkPolicy) -> tuple[Path, dict[str, Any]]:
    if args.duration <= 0 or args.duration > p.max_capture_duration_s:
        raise PolicyError(f"--duration must be in (0, {p.max_capture_duration_s}] s for PPK2 {p.serial}")
    mode, source_mv = "ampere", None
    if args.source_mv is not None:
        p.check_source_voltage(args.source_mv)
        mode, source_mv = "source", args.source_mv
    api = api_f(p.port)
    cap = capture(api, args.duration, mode, p.ampere_vdd_mv, source_mv, settle_s=args.settle_ms / 1000)
    d = storage.new_dir(args.out)
    summ = summarize(cap.current_ua, cap.duration_s, cap.dropped)
    summ.update(
        {
            "name": args.out,
            "serial": p.serial,
            "mode": mode,
            "vdd_mv": p.ampere_vdd_mv,
            "source_mv": source_mv,
            "measurement_setup": p.measurement_setup,
            "linked_device": p.linked_device,
            "firmware_note": args.note,
            "started_at": cap.started_at,
            "settle_s": cap.settle_s,
            "wall_s": round(cap.wall_s, 3),
            "complete": cap.complete,
        }
    )
    storage.save_raw(d, cap)
    storage.save_summary(d, summ)
    storage.plot(d, cap.current_ua, cap.sample_index, 100_000, f"{d.name} ({mode})")
    state.record(p.serial, mode=mode, dut_power="on", source_mv=source_mv)  # measure leaves the switch closed
    return d, summ


def cmd_measure(args: argparse.Namespace, api: ApiFactory) -> int:
    p = select(args.dev)
    d, s = _measure(args, api, p)
    _out(
        args,
        {"dir": str(d), **s},
        f"{d}\n  avg {s.get('avg_ua')} µA · max {s.get('max_ua')} µA · charge {s.get('charge_uc')} µC · "
        f"{s.get('samples')} samples, {s.get('dropped_samples')} dropped",
    )
    return 0


def cmd_analyze(args: argparse.Namespace, api: ApiFactory) -> int:
    d = Path(args.dir)
    cur, _, rate = storage.load_raw(d)
    a = analyze(cur, rate, args.threshold_ua, args.battery_mah, args.voltage_mv)
    res = a.as_dict()
    (d / "analysis.json").write_text(json.dumps(res, indent=2) + "\n")
    lines = [
        f"threshold {a.threshold_ua} µA{' (auto)' if a.threshold_auto else ''}",
        f"average   {a.avg_ua} µA",
        f"sleep     {a.sleep_ua} µA",
        f"wakeups   {a.active_events} ({a.wakeups_per_s}/s, mean active {a.mean_active_ms} ms)",
    ]
    lines += [f"  {s.name:<6} {s.time_s:>9.4f} s ({s.fraction * 100:5.1f}%)  avg {s.avg_ua} µA" for s in a.states]
    if a.battery:
        lines.append(
            f"battery   {a.battery['capacity_mah']} mAh → {a.battery['days']} days ({a.battery['assumptions']})"
        )
    _out(args, res, "\n".join(lines))
    return 0


def cmd_export_csv(args: argparse.Namespace, api: ApiFactory) -> int:
    d = Path(args.dir)
    cur, idx, rate = storage.load_raw(d)
    out = d / "current.csv"
    step = max(1, args.decimate)
    with out.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["time_s", "current_ua"])
        for i in range(0, cur.size, step):
            w.writerow([f"{idx[i] / rate:.6f}", f"{cur[i]:.4f}"])
    _out(args, {"csv": str(out), "rows": (cur.size + step - 1) // step}, str(out))
    return 0


def cmd_mode(args: argparse.Namespace, api_f: ApiFactory) -> int:
    p = select(args.dev)
    if args.mode == "source":
        if args.voltage is None:
            raise PolicyError("--voltage is required for source mode")
        p.check_source_voltage(args.voltage)
        api = api_f(p.port)
        api.use_source_meter()
        api.set_source_voltage(args.voltage)
        _out(
            args,
            {"serial": p.serial, "mode": "source", "voltage_mv": args.voltage},
            f"PPK2 {p.serial}: source mode at {args.voltage} mV (DUT power unchanged; use `ppk power on`)",
        )
    else:
        api = api_f(p.port)
        api.use_ampere_meter()
        api.set_source_voltage(p.ampere_vdd_mv)
        _out(args, {"serial": p.serial, "mode": "ampere"}, f"PPK2 {p.serial}: ampere mode")
    return 0


def cmd_power(args: argparse.Namespace, api_f: ApiFactory) -> int:
    """DUT power. Default = ampere-meter pass-through (allowed by every policy; never sources a voltage).
    With --source-mv the PPK2 *sources* that voltage, which needs the ampere+source policy and its limits."""
    p = select(args.dev)
    on = args.state == "on"
    api = api_f(p.port)
    if args.source_mv is not None:
        p.check_source_voltage(args.source_mv)
        mode = "source"
        if on:
            api.use_source_meter()
            api.set_source_voltage(args.source_mv)
    else:
        mode = "ampere"
        api.use_ampere_meter()  # explicit, so a previous `ppk mode source` can never leave it sourcing
        api.set_source_voltage(p.ampere_vdd_mv)  # logic reference only in ampere mode (ppk2-api requires it)
    api.toggle_DUT_power("ON" if on else "OFF")
    state.record(p.serial, mode=mode, dut_power=args.state, source_mv=args.source_mv)
    what = "pass-through (ampere mode)" if mode == "ampere" else f"source {args.source_mv} mV"
    _out(
        args,
        {"serial": p.serial, "dut_power": args.state, "mode": mode, "source_mv": args.source_mv},
        f"PPK2 {p.serial}: DUT power {args.state} via {what}",
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="ppk", description="PPK2 measurements (policy enforced by ncsbox)")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def dev(p: argparse.ArgumentParser) -> argparse.ArgumentParser:
        p.add_argument("--dev", metavar="SERIAL")
        p.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        return p

    dev(sub.add_parser("list", help="attached PPK2s"))
    dev(sub.add_parser("info", help="policy and measurement setup"))
    m = dev(sub.add_parser("measure", help="capture (ampere-meter mode by default)"))
    m.add_argument("--duration", type=float, required=True, metavar="S")
    m.add_argument("--out", metavar="NAME")
    m.add_argument("--note", help="firmware configuration being measured (stored in summary.json)")
    m.add_argument("--source-mv", type=int, help="measure in source mode at this voltage (if policy allows)")
    m.add_argument("--settle-ms", type=int, default=1000, help="discard this long after start (PPK2 settling)")
    a = dev(sub.add_parser("analyze", help="active/idle states, wakeups, battery life"))
    a.add_argument("dir")
    a.add_argument("--threshold-ua", type=float)
    a.add_argument("--battery-mah", type=float)
    a.add_argument("--voltage-mv", type=float)
    e = dev(sub.add_parser("export-csv"))
    e.add_argument("dir")
    e.add_argument("--decimate", type=int, default=1, help="keep every Nth sample")
    md = dev(sub.add_parser("mode", help="source mode (only if allowed) or back to ampere"))
    md.add_argument("mode", choices=["source", "ampere"])
    md.add_argument("--voltage", type=int, metavar="MV")
    pw = dev(sub.add_parser("power", help="DUT power on/off: ampere-mode pass-through (default) or --source-mv"))
    pw.add_argument("state", choices=["on", "off"])
    pw.add_argument("--source-mv", type=int, help="source this voltage instead (needs the ampere+source policy)")
    return ap


COMMANDS = {
    "list": cmd_list,
    "info": cmd_info,
    "measure": cmd_measure,
    "analyze": cmd_analyze,
    "export-csv": cmd_export_csv,
    "mode": cmd_mode,
    "power": cmd_power,
}


def main(argv: Sequence[str] | None = None, api_factory: ApiFactory = open_api) -> int:
    args = build_parser().parse_args(argv)
    try:
        return COMMANDS[args.cmd](args, api_factory)
    except PolicyError as e:
        if args.json:
            print(json.dumps({"error": str(e), "kind": "policy"}))
        else:
            print(f"ppk: {e}", file=sys.stderr)
        return 3
    except (OSError, ValueError) as e:
        if args.json:
            print(json.dumps({"error": str(e), "kind": type(e).__name__}))
        else:
            print(f"ppk: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
