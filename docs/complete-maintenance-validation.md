# Complete maintenance jobs

Final validation: **1,382 tests passed in 71.23 seconds**, with dependency deprecation warnings from cached test dependencies. Browser validation passed four live-panel layouts (12 stage checks, including the pass counter) and 12 database settings/worker recovery combinations, with zero JavaScript errors or radio submissions. Changed Python syntax, documentation links and `git diff --check` passed.

Logs: `/tmp/noticeecho-complete-job-verified-suite.log`, `/tmp/noticeecho-complete-job-edge-tests.log`, `/tmp/noticeecho-complete-job-browser.log`. Settings/recovery browser artifacts: `/tmp/noticeecho-complete-job-browser/`. The affected installation was not purged or compacted during implementation.

Scheduled and manual maintenance now repeat short cleanup/metadata passes within one job until all eligible work in its captured range is processed. Normal jobs create one verified backup before all passes; Force jobs retain their explicit no-new-backup behaviour. Table protection and saved retention limits are unchanged. Offline compaction remains a separate action.

## Completion and safety

- Capture settings, cutoff time and maximum row IDs once; arrivals beyond those IDs are left for a later job.
- Release the database mutex between batches, pause 0.2 seconds between passes, and keep completed tables out of later scans unless dependencies require revisiting them.
- Accumulate deletion, scan and metadata reduction totals throughout the job; display its current pass number.
- Keep in-memory per-table cursors and batch sizes as well as durable progress, so a failed cursor save cannot repeatedly restart the protected prefix.
- Stop after three consecutive passes without forward progress, with an explicit contention/interruption reason. Do not report successful completion for that job.
- Stop between work units on shutdown, preserving committed work. Stopped jobs skip checkpoint/optimization and expensive final counts. Normal backup verification remains mandatory before deletion.

## Tests

[test_complete_maintenance.py](../tests/test_complete_maintenance.py) artificially limits each table to tiny passes and verifies one normal/Force job finishes a backlog requiring multiple passes, preserves pending/identity anchors and reports cumulative deletions. Normal backup creation is called exactly once; Force calls it zero times. Other tests cover stopped/no-progress jobs, new old-dated arrivals outside the captured range, the following job handling those arrivals, shutdown after committed work and repeated cursor-save failures without protected-prefix rescans.

The live-panel browser checks assert the pass counter in both themes and mobile/desktop widths. Existing database settings, Force confirmation and worker recovery checks remain covered. All checks use temporary databases and disabled/mock radios; the affected installation was not accessed or purged.
