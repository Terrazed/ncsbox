Write a report to `/workspace/reports/report-<YYYYmmdd-HHMM>.md` (use the current date/time) with these sections. Keep it factual, cite evidence, and mark what was verified on hardware versus inferred from code.

1. **Summary**: 5–10 lines, the most important findings first.
2. **Application overview**: purpose, board targets, NCS version, key Kconfig/DTS settings, architecture, modules/threads.
3. **Build results**: warnings (grouped), memory usage (FLASH/RAM per image).
4. **Hardware test results**: what was flashed and on which device, what was observed, relevant log excerpts.
5. **Issues found**: one subsection per issue with severity (critical/high/medium/low), evidence, `file:line`, and a suggested fix.
6. **Modifications made**: summary of the commits on `agent/work` with `git diff --stat baseline..agent/work` and the rationale for each change. Mention uncommitted changes.
7. **Power measurements**: only if `/workspace/measurements` contains captures.
   - Setup (verbatim measurement setup) and the firmware configuration measured.
   - Table of captures: name, duration, average, peak, sleep current, charge.
   - State analysis (`ppk analyze`).
   - Plots embedded with relative links (`../measurements/<dir>/plot.png`).
   - Before/after comparison for each optimization.
   - Battery-life estimate with stated assumptions.
   - Caveats (logging enabled, sample drops, ...).
8. **Open questions / next steps**
9. **Appendix**: the important commands that were run.

When done, reply with the report path only.
