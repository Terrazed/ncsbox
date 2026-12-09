---
title: Full analysis
---
Analyze the application in /workspace/app end to end:
1. Understand its purpose, architecture, threads and configuration (Kconfig, devicetree, overlays).
2. Build it for the attached board with the active NCS version. Fix nothing yet; record all warnings.
3. Flash it, capture the boot log and the runtime behaviour over UART/RTT.
4. Review the code for bugs, robustness issues and NCS/Zephyr misuse. Verify suspicions on hardware where possible.
5. Propose fixes; implement the clearly safe ones on the `agent/work` branch and re-test.
Keep the journal up to date. When finished, write the report.
