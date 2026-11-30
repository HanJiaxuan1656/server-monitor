# Frontend reliability verification — 2026-11-30

Scope: the existing monitor frontend, its CSS, and Node/pytest frontend regressions. No real SSH, production restart, commit, or push was performed.

## Changes

- Start the four managed polling schedules before issuing the initial page requests, so scheduler initialization cannot cancel the first summary request.
- Ignore successful history/GPU-usage responses after cancellation, including transports that deliver a response despite AbortSignal cancellation. Preserve the existing cache, range-version, node-switch, and response-body safeguards.
- Render unknown detail and fleet memory bars with a neutral color and a valid zero-percent width. Add the existing visual language for unknown GPU status and stale-sample notices.
- Show temperature-validity coverage in both initial and patched fleet views, including the first high-temperature result.
- Pause an accepted manual refresh's result and final summary GETs while hidden. Cancel in-flight result reads silently, discard late results, and continue querying the original accepted task after visibility returns. Restore visibility never reissues the POST.
- Include the independent reliability script in tests/test_frontend.py.
- Prevent automatic and manual detail responses from rolling a newer completed refresh back to older data. Both paths share per-node commit versions and completed-task watermarks.
- Join duplicate node and overview refresh requests; preserve the overview busy state until every node and the final summary finish. Independent explicit actions for different nodes remain available.
- Calculate initial, patched, and validity-corrected GPU mean text/bar/color from the same valid readings. An invalid zero no longer halves a valid 100-percent reading.
- Preserve unknown gaps in CPU/memory sparklines through segmented SVG paths; preserve real zero and isolated measured points. All-unknown main history retains its existing axes with an explicit missing-measurement notice.
- Disclose memory and both network directions' valid-node coverage in initial and patched fleet summaries.
- Allow the existing narrow-screen header to wrap, move node tabs to a full subsequent row, and keep header controls inside the viewport.
- Route both automatic and manual-final summary reads through one request-generation commit gate. A late summary from either path or an independent batch cannot roll back newer fleet/tab state.
- Label unknown and stale GPU tabs explicitly instead of calling unavailable allocation information fully occupied.
- Keep the narrow-screen action group right-aligned so the alert panel, as well as its button, remains within the viewport.
- Compute network totals and peaks from complete valid RX/TX pairs only. Unknown directions remain visible independently; incomplete samples break the network sparkline and cannot become a fabricated zero peak.

## Test-first evidence

The added behavior regressions failed against the previous implementation with these observed failures before the corresponding fixes:

- Scheduler startup cancelled the initial summary request.
- History rendered a cancelled late success.
- Unknown detail memory emitted invalid CSS.
- A hidden page did not cancel an in-flight refresh result query.
- Manual refresh issued its final summary GET while hidden.
- A late automatic detail response rolled back a completed manual refresh; the inverse response order was also covered.
- An invalid zero was included in the initial GPU mean bar alongside a valid 100-percent reading.
- Repeated overview refresh clicks created a second batch; the first completed node could release the busy button while other nodes or the summary remained pending.
- A global batch guard silently dropped an independent explicit action for another node; the final implementation uses target-specific joins.
- Unknown sparkline samples were rendered as zero; all-unknown main history showed unexplained empty axes.
- Initial memory/network aggregates omitted their valid-node coverage.
- The integrating Chromium test observed the alert button extending past the 390-pixel viewport before the responsive fix.
- A late automatic summary rolled back a newer manual-final summary; the added regression also covers the reverse path and independent final-summary batches.
- An all-N/A GPU tab claimed 0/1 fully occupied; stale data had the same misleading allocation wording.
- The integrating Chromium test observed the 330-pixel alert panel at x=-102.84375 on a 390-pixel viewport before right-aligning the action group.
- Initial network peak calculations fabricated totals from incomplete RX/TX pairs rather than showing unknown.

## Verification results

Commands executed from server-monitor on 2026-11-30:

| Command | Observed result |
| --- | --- |
| node --check static/monitor.js | Exit 0 |
| node tests/js_smoke.js | Exit 0; existing loading/cache/cancellation/error/race regressions and JS smoke OK |
| node tests/js_reliability.js | Exit 0; 20 behavior checks and JS reliability OK |
| D:/xuan/Apps/Anaconda/python.exe -m pytest tests/test_frontend.py -q | 19 passed in 0.64s on the latest frontend rerun |

The reliability script exercises the actual monitor.js code in a controlled DOM/transport environment. It covers unknown versus measured zero, elapsed-time chart coordinates and segment breaks, startup request lifetime, cancelled late range success, all four polling resources, pause/resume, manual operations while paused, visibility restoration, 202 completion watermarks (including offline completion and a newer running task), hidden refresh result cancellation and resume without duplicate POST, hidden final-summary suspension, neutral unknown bars, initial temperature coverage, automatic/manual detail races in both response orders, valid-only GPU means and style recovery, overview batch lifecycle and joins, independent explicit actions, sparkline unknown gaps, all-null history explanation, initial/patched fleet memory/network coverage, summary-generation races across both paths and independent batches, unknown/stale allocation badges, and complete-pair network totals/peaks/unknown gaps.

## Rendered QA boundary

Browser plugin not available in this session's listed plugins/skills, so the repository's real Chromium/Playwright e2e workflow is the rendered-validation path. Against the final code, including the summary/badge/network/panel follow-up, the integrating agent ran .venv/Scripts/python.exe -m pytest e2e -q --tb=short: **10 passed in 14.05s**. Coverage includes 390-pixel header and alert-panel bounds and a 1440-pixel capture, login/CSRF/202 refresh, unknown versus measured zero, stale allocation and recovery, pause, one-time visibility restoration, a manual hidden refresh retaining its accepted task, node-switch isolation, partial cluster completion, real chart coordinates, and gap hover.

The integrating agent visually inspected the final dashboard-1440.png and dashboard-390.png screenshots in the task's visualization directory. Both rendered correctly, and the narrow-screen controls and alert panel stayed within the viewport. This frontend subtask did not independently inspect those captures; its direct passing evidence is the Node/pytest commands above. The final independent frontend review completed and approved the result after independently rerunning syntax, smoke and all 20 reliability checks. Full integrated pytest, dependency and acceptance boundaries are recorded in IMPLEMENTATION.md.
