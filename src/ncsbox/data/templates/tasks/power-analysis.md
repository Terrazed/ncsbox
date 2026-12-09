---
title: Power analysis
---
Characterize and reduce the current consumption of the application using the attached PPK2:
1. Read `hw-info` and the measurement setup. Confirm the wiring matches what you will measure; if not, stop and ask.
2. Build a measurement configuration: disable logging/serial/RTT where possible, and record the exact configuration.
3. Capture a baseline (`ppk measure --duration 30 --out baseline`) and run `ppk analyze` on it.
4. Characterize the current per application state (sleep, advertising/connection, sensor reads, ...) and find unexpected wakeups.
5. Propose optimizations. Implement them one at a time on `agent/work`, and capture before/after for each.
6. Report per-state currents, wakeup frequency, the before/after table and a battery-life estimate with its assumptions.
