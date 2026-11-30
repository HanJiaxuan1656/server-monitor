# Storage and parser verification — 2026-11-30

## Scope

This handoff covered `server-monitor/monitor_storage.py`, `monitor_parser.py`,
`monitor_metrics.py`, and their storage/parser tests. Existing GPU validity,
nullable metrics, transactional writes, resumable migration, and history
selection changes were inspected and verified. This finishing pass changed
only `monitor_storage.py`, `tests/test_storage_quality.py`, and this report.

## Fix applied

The initial reproduction of
`test_backup_does_not_reuse_an_unrelated_existing_archive` failed because a fixed
`.bak-gpu-quality-v1` filename caused an unrelated existing archive to be treated
as a valid migration backup.

`_backup_before_migration` now reserves a unique filename with
`tempfile.mkstemp` in the database directory, closes its descriptor before
opening SQLite, takes a consistent SQLite backup, and makes the archive a
standalone DELETE-journal file. If opening or copying the destination fails,
only the newly reserved partial file is removed. Existing archives stay intact.

The original regression plus two new failure-stage cases were observed failing
before the production fix and passing afterward: **3 failed → 3 passed**. The
new cases inject an interrupted destination open and an interrupted copy, and
assert that the pre-existing unrelated archive is preserved without a partial
backup remaining.

The integration follow-up added the storage state needed for a migration startup
gate and explicit current availability status. Four focused assertions failed before the
implementation and passing afterward. `stats()` now always provides:

| Field | Contract |
| --- | --- |
| `enabled` | Storage initialized successfully; a subsequent read/write failure does not clear this, so sample writes can retry. |
| `available` | Initialized, this stats call successfully read the database, and the latest completed sample write did not fail. |
| `migration_pending` | A required legacy/unfinished GPU-average migration has been discovered but has not completed. |

`init_storage` sets pending before a required backup/ALTER and detects a
partially backfilled schema from its missing completion marker. The flag stays
true after failure, including a same-path retry that temporarily cannot connect,
and clears only after migration completes. An unavailable unrelated storage path
does not inherit another database's pending state. Ordinary storage failure
therefore remains distinguishable from migration failure for the app's startup
decision. The app-side migration gate and health consumer were completed and
included in the final integrated verification; see IMPLEMENTATION.md.

A failed `record_sample` sets the recent sample-write error flag without
disabling initialized storage. The next successful commit clears it;
initialization resets it. Existing real COUNT queries remain the read probe,
while this small write-error flag also exposes disk/write rejection when SELECT
still succeeds.

## Contract checks

- GPU allocation is `unknown` when utilization or memory readings are invalid;
  invalid data cannot mark a GPU free. Valid zero remains distinct from unknown.
- Persisted invalid CPU, memory, network, GPU utilization, and GPU memory
  percentages become SQL/JSON null. GPU averages use available valid readings.
- A sample and its process snapshot commit or roll back together. A failed write
  does not advance throttling. Per-node pending reservations reject a duplicate
  write while allowing another node to proceed.
- Legacy migration takes its backup before ALTER, preserves old CPU zeros and
  legacy GPU zeros, backfills `gpu_util_avg` in committed batches, and creates the
  covering quality index. A trigger-induced failure in the second batch left
  the first two rows and cursor committed; the retry resumed and completed all
  five rows without creating a second pre-ALTER backup.
- History preserves endpoints subject to caller budget (one point returns the
  latest; two return the endpoints). Budgets 1–8 and 120 stay bounded; available
  small budgets prioritize CPU, memory, and GPU peaks before valleys.
- A new integration regression uses two time buckets with 90 versus 11 samples.
  With a 14-point budget, both endpoints and all 12 independent CPU/memory/GPU
  minima and maxima survive. This verifies time bucketing rather than a split
  based on row count.
- Segments are computed from the narrow unsampled rows. Existing null/gap cases
  and new per-series null regressions show that a hidden unknown reading splits
  only its own curve. A gap exactly equal to the threshold does not split other
  curves. Slower polling increases the threshold to
  `3 * max(storage_interval, poll_interval)`.
- The narrow query uses `idx_samples_quality` as a covering index without a
  temporary sort. A 20,001-row history decodes only the final 120 selected JSON
  rows. Narrow selection and wide-row reads share one SQLite read snapshot;
  large selected-ID batches stay below the 999-variable compatibility limit.

## Fresh verification

Working directory: `server-monitor`. Interpreter: `D:/xuan/Apps/Anaconda/python.exe`.

```powershell
& 'D:/xuan/Apps/Anaconda/python.exe' -m pytest tests/test_storage_quality.py tests/test_history_storage_queries.py tests/test_parser.py tests/test_gpu_storage_queries.py tests/test_storage.py -q --tb=short
```

Final result after the migration/availability follow-up: **147 passed in 4.18s**,
exit code 0. Earlier full runs were **140 passed in 25.35s** after the backup fix
and **144 passed in 16.25s** after the four history audit cases.

Scoped `git diff --check` completed with exit code 0. No app, frontend, E2E,
conftest, or existing documentation files were edited by this pass. No commit,
push, production restart, or real SSH connection was performed.
