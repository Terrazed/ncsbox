---
title: Low-power check
variables:
  target_sleep_ua: "Target sleep current in µA"
---
Verify that the sleep current of the application meets the target of **{{ target_sleep_ua }} µA**.
1. Build with logging and serial disabled; record the configuration.
2. Let the device settle into its idle state, then capture at least 60 s (`ppk measure --duration 60 --out sleep-check`).
3. Run `ppk analyze` and report the sleep current, the wakeup frequency and the average current.
4. If the target is not met, find the cause (peripherals left on, GPIO leakage, timers, logging) and report it with evidence.
Answer clearly: PASS or FAIL against {{ target_sleep_ua }} µA, with the numbers.
