---
title: Find crash
---
The application crashes, faults or resets unexpectedly. Find the root cause:
1. Build with debug info (CONFIG_DEBUG_OPTIMIZATIONS=y, CONFIG_ASSERT=y, CONFIG_THREAD_NAME=y) and reproduce on the DK.
2. Capture the fault output (UART/RTT) and decode addresses with `arm-zephyr-eabi-addr2line -e build/<app>/zephyr/zephyr.elf`.
3. If needed, use JLinkGDBServer + gdb in batch mode to inspect the fault state.
4. Identify the root cause with evidence, implement a fix on `agent/work`, and verify the crash no longer occurs.
Write the report when done.
