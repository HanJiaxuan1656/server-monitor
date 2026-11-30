# Telemetry reliability implementation — 2026-11-30

Approved plan: current chat, based on 394c286. No separate spec file.
Workspace: isolated codex/telemetry-reliability branch. The user authorized GitHub publication on 2026-11-30; do not merge, restart production or connect real SSH nodes as part of delivery.

## Progress
- Baseline: 320 pytest passed before implementation; clean checkout.
- Test isolation: completed; temporary config, empty .env, fixed test credentials and temporary databases are installed before app import. Real SSH is blocked during collection and each test.
- GPU validity and nullable metrics: completed; unknown readings stay distinct from valid zero, aggregates disclose coverage, and unknown/stale GPUs cannot enter the allocation pool.
- SSH trust: completed; strict parsing, lock/reload/compare for TOFU, atomic saves and connection cleanup have regression coverage.
- Async refresh, watchdog and health: completed; single-flight task IDs, HTTP 202, actual-start watchdogs, late-result rejection, freshness, collector recovery and bounded shutdown are covered.
- Atomic storage, migration, extrema and segment-aware history: completed; atomic sample/process writes, retry reservations, SQLite backups, resumable migration, narrow extrema selection and pre-sampling segments are covered.
- Frontend validity, async refresh, charts and polling: completed; nullable rendering, task completion tracking, shared response guards, actual-time charts, pause/visibility cancellation and manual operations are covered.
- Universal dependency locks and CI: implementation and local validation completed; three hash locks, startup installation and the requested CI matrix are configured. Remote CI execution remains a separate acceptance item.
- Real Chromium tests and documentation: completed locally; the real Flask/Jinja/static-resource workflow passed all 10 browser tests, and README plus the verification records are synchronized.

Implementation and local acceptance are complete as of 2026-11-30 (Asia/Shanghai). At the end of implementation, the changes were uncommitted in this isolated worktree at baseline HEAD 394c286. The GitHub delivery section below records the subsequent publication authorization and fresh checks. No merge, production restart or real SSH connection was performed during implementation or delivery verification.

## Final integrated verification

The integrating agent completed the following commands against the final code on 2026-11-30. Working directory: server-monitor; Python: the isolated project .venv (Python 3.14.6); Node: 22.23.2.

| Command | Observed result |
|---|---|
| .venv/Scripts/python.exe -m pytest tests -q --tb=short | 409 passed in 16.72s |
| node --check static/monitor.js | Exit 0 |
| node tests/js_smoke.js | Existing regression groups passed; JS smoke OK |
| node tests/js_reliability.js | 20 behavior checks passed; JS reliability OK |
| .venv/Scripts/python.exe -m pip check | No broken requirements found |
| .venv/Scripts/python.exe -m pytest e2e -q --tb=short | 10 passed in 14.05s |
| git diff --check | Exit 0; no whitespace errors |

The project .venv was installed successfully with pip install --require-hashes -r requirements-e2e.lock.txt. Runtime, development and browser-test locks were generated with uv pip compile --universal and reproduced offline. Windows/Python 3.10, Windows/Python 3.14 and Linux/Python 3.14 target-resolution dry-runs passed; these are dependency-resolution checks, not executions on those platforms.

Chromium covered login/CSRF, unknown versus measured zero, HTTP 202 completion, stale allocation and recovery, pause/resume, hidden-page cancellation and task resumption, node-switch isolation, cluster partial failure, actual SVG time coordinates, gaps and hover behavior. The final rendered desktop (1440px) and mobile (390px) screenshots were visually inspected, including the mobile controls and alert-panel bounds. Browser-plugin control was unavailable, so the independent Python Playwright/Chromium test suite was used. Failure screenshot/trace capture is configured.

Final independent frontend and backend reviews found no remaining important confirmed defects in their reviewed scopes and approved the result. Earlier test-first failures and scoped passing evidence remain in FRONTEND_REPORT.md, STORAGE_REPORT.md and TRUST_TOOLING_REPORT.md.

## Separate acceptance and delivery boundaries

- GitHub Actions is configured for Windows/Python 3.10/Node 18, Windows/Python 3.14/Node 22 and Ubuntu/Python 3.14/Node 22, with an independent Ubuntu Chromium job. Before the GitHub delivery below, no remote run had been triggered because these changes had not been pushed; remote results are not claimed by the local verification records.
- Real SSH cluster acceptance was not executed. Automated tests use fake collection results and prohibit real SSH connections.
- At the initial delivery checkpoint, reliability application changes were limited to the isolated codex/telemetry-reliability branch. The user subsequently explicitly authorized publishing to main and retaining only main; the compatibility follow-up below records that scope. The launcher follow-ups below were also delivered to the original D:\服务器检测中心 launcher and its two standalone helper modules; original app.py, configuration, database and running service were not changed during verification.

## Shared contracts
- Keep raw detail numeric values plus existing *_valid flags. Summary invalid scalar values are null and carry validity flags. GPU free=false when invalid/stale; allocation_state is unknown/free/busy.
- Refresh POST returns 202: {server_id, refresh:{id:<per-node integer>,state:queued|running|completed|timed_out,completed_id:<integer>}} alongside cached detail. Detail GET includes same refresh metadata. completed_id>=requested id ends frontend waiting (offline is also a completed result).
- History page returns {points,total,start_ms,end_ms,sample_interval_ms}. Each point has {ts_ms,cpu,mem,gpu_util_avg,gpus,segments:{cpu:<integer|null>,mem:<integer|null>,gpu:<integer|null>}}. Null is unknown. Segments are computed BEFORE decimation; gap threshold=3*max(storage_interval,poll_interval). Only selected wide rows/JSON are read.
- Storage get_history_page gains optional poll_interval=1 parameter; app forwards configured poll interval. Points are already bounded; app and browser do not decimate again.
- Detail/summary freshness: last_success_ms, sample_age_seconds, stale; threshold=max(45,3*poll_interval), use monotonic clocks.
- Health 200/ok iff collector alive, tick age<=5 seconds, storage available, no stale online/loading nodes (45s startup grace). Offline node alone does not degrade health. No DB path in anonymous response.
- Pause and document.hidden stop every automatic page task and silently cancel automatic in-flight requests. Explicit manual operations remain available. Resume refreshes each relevant resource once.

## Integration and rulings
| Shared surface | Producer / consumer | Decision |
|---|---|---|
| GPU status | parser -> app -> browser | Preserve numeric raw values/flags, expose allocation_state and nullable summary values. |
| history schema | storage -> app -> browser | Additive metadata; no second sampling; legacy zeros remain unchanged. |
| refresh lifecycle | app -> browser | Monotonic task ids and completed watermark prevent races with the next background task. |
| test environment | test foundation -> all tests | Temporary files and hard-fail SSH boundary, no real config import. |

Ruling: Parallel implementation is limited to disjoint owned files. App and integration remain with root; storage/parser, frontend, and trust/test-tooling have separate owners. This follows current proactive delegation and prevents conflicting writes.
Ruling: Keep the approved plan in this human-readable ledger instead of creating separate repeating spec documents.
Ruling: Publish a completed task watermark only after its success/failure cache state, and read the watermark before taking a detail cache snapshot. Automatic and manual browser responses share commit/version guards.
Ruling: Keep a timed-out task's in-flight reservation until its worker ends. SSH manager generations prevent closed or timed-out connections from registering again; late results cannot replace timeout state.
Ruling: Required database migration must complete before collection starts. Ordinary storage failure remains a degraded real-time mode with retryable sample writes.
Ruling: Preserve legacy historical zero values and the single-process Flask/Paramiko/SQLite/plain-JavaScript architecture. No second history decimation occurs in app or browser.

## Launcher follow-up — 2026-11-30

The user reported that double-clicking the launcher in D:\服务器检测中心 immediately closed its window. A side-effect-free configuration summary confirmed port 5000; an existing Python process was listening there, and GET http://127.0.0.1:5000/ returned HTTP 200 with the monitoring dashboard title. The port-conflict branch printed its error and immediately exited without pausing. Configuration failure and missing-port-summary branches had the same visibility gap. These branches already existed at baseline; the isolated reliability work had only changed dependency installation to use the runtime lock.

Both the original launcher and the isolated-worktree launcher now preserve those three failure messages until a key is pressed. The port-conflict message also provides the existing access address. Exit code 1, port-owner preservation, UTF-8 without BOM and CRLF line endings are retained. The original launcher's dependency installation remains unchanged; no reliability application files were copied into the original checkout. No service was started, stopped or restarted, and no real SSH connection was made.

The new tests/test_launcher.py copies the real launcher and side-effect-free config loader into temporary directories, uses an app-start sentinel instead of the real application, and keeps stdin open to verify that failure output actually waits for acknowledgement. Test-first evidence: **3 failed** before the fix (two exited instead of waiting; one silently omitted its error) and **3 passed** after it. The same three isolated scenarios were also executed successfully using a copy of the original D: launcher.

Latest verification after the launcher fix:

- .venv/Scripts/python.exe -m pytest tests/test_launcher.py tests/test_config.py -q --tb=short: **29 passed in 4.40s**.
- .venv/Scripts/python.exe -m pytest tests -q --tb=short: **412 passed in 21.05s**.
- Independent launcher review approved the change and separately ran the 29 scoped tests successfully.

The earlier Node and Chromium evidence above remains the final frontend verification; this follow-up changes only the launchers, their regression tests and documentation.

## Restart-on-double-click follow-up — 2026-11-30

The user explicitly requested that another double-click restart an already-running instance. This replaces the previous launcher behavior for verified instances of this project. Other applications and unverifiable listeners are still preserved.

- The batch entrypoint is now ASCII with CRLF line endings; Python owns all Chinese output and the startup/restart flow. The reported Chinese-token-as-command error was not consistently reproducible against the previous script, so no specific encoding root cause is claimed. The new entrypoint removes Chinese command parsing from CMD entirely.
- monitor_process.py inspects IPv4/IPv6 listening owners, Python image, actual process working directory, parsed script path and process creation time using Windows APIs. Every listener is verified before stopping any; inaccessible, cross-bitness, foreign or ambiguous processes are left running. Verified process handles are retained through stopping to avoid PID reuse. A new owner appearing afterward is reported, never stopped in another sweep.
- The legacy relative python -u app.py instance in the original directory was verified by read-only inspection. Legacy instances lack a cooperative shutdown event and are ended only after project identity is established. Newly launched instances use a PID-and-creation-time-bound local event to request KeyboardInterrupt, allowing finally/atexit cleanup; the launcher waits up to 40 seconds before a bounded force-stop of that verified instance.
- A startup lock coalesces simultaneous clicks. A token-bound startup receipt carries the actual worker PID and creation time, so Windows venv forwarding processes are not mistaken for the service. A parent interruption stops only its own recorded child generation. Startup waits for the new worker to own the listening port before opening the browser. Dependencies are checked before stopping a working instance.
- The original D:\服务器检测中心 received only 启动服务器监控.bat, server-monitor/monitor_launcher.py and server-monitor/monitor_process.py. All three were verified byte-for-byte against the worktree. No other reliability application changes were copied there. Its configuration, database and live monitoring process were not modified or restarted during verification. The next user double-click performs the requested restart.

Test-first evidence: the two restart scenarios and help-with-invalid-config check first failed against the old entrypoint; the Windows process module first failed 12 core checks plus 4 shutdown-event/generation checks before implementation. Integration also reproduced and fixed an uncaught port-inspection traceback and incorrect success status for unknown CLI arguments.

Final verification against the delivered code:

| Check | Observed result |
|---|---|
| .venv/Scripts/python.exe -m pytest tests -q --tb=short | **434 passed in 40.48s** |
| Launcher/config/process integration before the final CLI-status regression | **50 passed in 22.06s** |
| Final unknown-argument regression | **1 passed**, after its observed failure |
| Independent launcher/config review | Approved; **34 passed in 22.96s** before the final CLI-status regression |
| Deployed D: files, copied into temporary sandboxes and run with the actual Conda interpreter | Legacy restart, managed restart and unrelated-listener preservation all passed |
| Original launcher --help | Exit 0; Chinese help and --no-browser displayed correctly |

The real port-5000 service remained PID 187144 with its original start time and returned HTTP 200 after deployment. Tests used safe socket-only fake applications and isolated configuration; no real SSH connection or production restart was performed. Frontend files were unchanged, so the previously recorded Node/Chromium results were not rerun for this launcher-only change.

## GitHub branch delivery — 2026-11-30

The user initially authorized committing and pushing the completed work to GitHub on codex/telemetry-reliability in origin, repository HanJiaxuan1656/server-monitor. The later instruction to publish to main and retain only main supersedes that initial branch destination; production restart remains outside this publication task. Earlier subtask statements about uncommitted changes or unexecuted remote CI describe their pre-delivery state.

Fresh pre-push verification against the delivery tree:

- Full pytest: **434 passed in 45.30s**.
- Real Chromium: **10 passed in 17.65s**.
- Node syntax, smoke regressions and all **20 reliability checks** passed.
- pip check: **No broken requirements found**.
- Independent publication-boundary review found only the intended code, tests, dependency locks, CI and documentation among the 39 candidate files. Real configuration, credentials, SQLite files, virtual environments and browser artifacts are excluded.

This record is prepared before the Git push. The actual commit, remote branch update and any remote CI result must be confirmed from their corresponding tool results; passing local checks do not claim a remote CI pass.

## Main publication and Python 3.10 CI follow-up — 2026-11-30

The initial branch push succeeded at 2f39f3730e61437982dfe48bd128d2d928f47cce. GitHub Actions run 46342509101 then passed Windows/Python 3.14/Node 22, Ubuntu/Python 3.14/Node 22 and Chromium, but failed the Windows/Python 3.10/Node 18 pytest step. The user explicitly requested publishing the completed work to main and retaining only main. This authorizes normal fast-forward publication and removal of the integrated repair branch, without a force push or production restart.

An isolated Python 3.10.21 environment installed requirements-dev.lock.txt with pip --require-hashes and reproduced **431 passed / 3 failed**. Investigation identified two test-portability defects:

- The SQLite variable-limit fixture called Connection.setlimit(), unavailable on Python 3.10. Its execute boundary now rejects excessive positional parameters directly, preserving the 999-variable regression on every supported Python. All 14 history-query tests passed on both Python versions. A process-local mutation increasing the production batch size from 900 to 2000 produced the expected too-many-SQL-variables failure; no production storage code was changed.
- The no-console test used a handwritten wrapper that fell off the end after catching KeyboardInterrupt inside exec. Python 3.10 could retain STATUS_CONTROL_C_EXIT in that synthetic flow, although cleanup ran. The real launcher already explicitly exits through SystemExit(main()). The test now copies and runs the actual --run-app entrypoint with a socket-only fake application and checks exit 0, finally and atexit. Investigation briefly tried a signal-handling change; mutation evidence showed it was unnecessary, and all production launcher changes were reverted. An isolated mutation disabling the cooperative shutdown event fails the strengthened cleanup regression.

One parent-interrupt test also exceeded its existing 12-second budget in the initial reproduction. The original temporary log was already rotated, so no unsupported cause is assigned. With unchanged production code and unchanged timeout, the parent-interrupt and no-console pair passed 10 repeated rounds; both complete suites below subsequently passed.

Fresh verification of the final compatibility tree:

| Check | Observed result |
|---|---|
| Python 3.10.21 with Node 18.20.8, full pytest | **434 passed in 45.41s** |
| Python 3.14.6 with Node 22.23.2, full pytest | **434 passed in 50.25s** |
| Real Chromium interactions | **10 passed in 24.12s** |
| Node 18 and Node 22 | Syntax, smoke regressions and all **20 reliability checks** passed on each |
| pip check in both Python environments | **No broken requirements found** |
| Independent compatibility review | Approved the final test-only changes; production launcher diffs are empty |

The compatibility follow-up changes only tests and this record. Tests remain isolated from real configuration, SSH and the running D: service. Main publication does not deploy the reliability application into the original D: directory. Because main is checked out there, its original deployed commit can be detached without changing file bytes before moving the local main reference; the repair worktree can then check out the updated main and remove the integrated repair branch. Configuration, database, existing local launcher copies and all worktree directories are preserved.

This checkpoint is recorded before the compatibility push and renewed remote CI. Exact publication SHA, remote CI outcome and final branch inventory must be verified from the Git and GitHub results.

The subsequent compatibility commit 631b0a9 passed both local full suites, but remote run 46345276008 again failed only the Windows/Python 3.10 pytest step; the other three jobs passed. Main publication remains gated on the unresolved remote result. Because the public log endpoint returns 403 and the check annotation only exposes exit 1, CI now writes JUnit XML and, on failure, emits its escaped failure/error tracebacks and Python/platform context as check annotations. The reporting snippet was exercised on Python 3.10 with two synthetic failures, Unicode/percent/newline escaping and a missing-report fallback. This is diagnostic reporting, not a relaxation of pytest expectations or time budgets.

## Headless Python 3.10 shutdown race — 2026-11-30

The diagnostic-only commit e5aacbe passed all four jobs in remote run 46346165288. A focused local reproduction nevertheless identified the intermittent parent-interrupt timeout under CREATE_NO_WINDOW: Python 3.10's Popen.wait(timeout=0.25) caught KeyboardInterrupt after its deadline and retried its internal Windows wait with **-0.016000000294297934 seconds**. The trace remained inside that second wait before application cleanup was reached. Inspection of the installed subprocess.py confirmed that the remaining time was not clamped before conversion to the Windows millisecond timeout.

The launcher's lifetime loop now uses its existing child.poll() condition followed by time.sleep(0.25), keeping the main thread interruptible without the expired timed-wait branch. Exit-code mapping, child-generation verification, cooperative stop, cleanup, signal handlers and timeout budgets remain unchanged. This is the only additional production change.

The real-parent/real-venv-worker regression now starts the parent without a console and covers both a background-thread interrupt and a deterministic expired-wait interruption. The latter injects the observed negative remaining time and aborts a dangerous negative wait rather than hanging a test for days. It failed on the old loop with the expected negative-timeout error, then passed on the new loop while requiring exit 0, the worker's cleanup marker and a released port. The fixed headless threaded case passed 25 additional repetitions.

Fresh final-code verification:

- Python 3.10.21 / Node 18.20.8, full pytest with JUnit output: **435 passed in 41.55s**.
- Python 3.14.6 / Node 22.23.2, full pytest with JUnit output: **435 passed in 42.09s**.
- Launcher/process subset: **25 passed** on each Python version.
- Independent review approved the minimal lifetime-loop change and both real-worker interrupt scenarios.
- Earlier Chromium and both Node verification results above remain applicable; no application, frontend or dependency code changed in this shutdown follow-up.

The actual D: application and its deployed launcher copies remain untouched by this follow-up. The next push includes the race fix and its regression; fresh remote CI must pass before main publication.
