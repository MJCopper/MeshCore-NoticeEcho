# Retention progress and smaller query batches

Validation: **1,371 tests passed in 70.54 seconds**, using cached dependencies with dependency deprecation warnings. All **12 maintenance/worker browser checks passed**, with no JavaScript errors or radio submissions. Changed Python syntax, documentation links and `git diff --check` passed. Logs: `/tmp/noticeecho-retention-progress-completed.log` and `/tmp/noticeecho-retention-progress-browser.log`. Browser artifacts: `/tmp/noticeecho-retention-progress-browser/`.

The reported run was deferred, removed 149 catalogue rows and removed no History rows. The affected installation's saved retention values and exact query deferrals were not provided, so its precise eligible-row count is not established. Review identified a scheduling defect consistent with the report: early tables could consume the shared run budget repeatedly before History received any work.

## Change

- Cleanup gives each table one batch per turn, prioritises History on a new scan and persists the next waiting table plus per-table row cursors.
- Query timeouts retry smaller batches, down to one candidate. Busy tables defer without blocking other tables. Fast successful delete batches can grow again toward the existing maximum of 50.
- Changed retention settings reset row cursors so newly eligible earlier IDs are revisited immediately. Age limits and protection are still rechecked within each write transaction.
- Removing expired scope evidence revisits History; deleting old History revisits linked transmission logs, so turn order does not leave newly eligible dependencies behind.
- Metadata sharing also adapts its batch size after query interruption. Reported records/bytes count only committed changes, with rollback/cursor protection unchanged.
- The Database Maintenance page shows the actual last-run retention settings, deferred table/reason details, committed metadata records/bytes and a resume explanation.

The limits remain ten seconds of cleanup work and five seconds of metadata sharing, subject to existing filesystem-I/O limitations. Deferred work remains resumable. No retention values or delivery protections were relaxed, and no automatic live compaction was added. Physical database size still falls only through offline compaction.

## Tests

[test_maintenance_fairness.py](../tests/test_maintenance_fairness.py) deterministically reproduces a slow catalogue using the whole run budget, then verifies a subsequent run reaches and deletes eligible History. Other tests verify smaller History batches, protected anchors/pending records, committed-only metadata accounting after rollback, revisiting linked logs and cursor reset after a shorter policy is saved.

The existing database browser checks verify the saved-limit and metadata explanations in both themes at mobile/desktop widths. Tests use isolated databases and mock/suppressed radios. The affected installation was not accessed or purged.

## Operator sequence

Deploy the update, save the intended limits, then run Force maintenance / purge. Check **Last run used**, **Deferred …** and **History metadata** on the page. If deferred, run again to resume from saved progress. Protected records may remain older than the configured limit. Once reusable space has grown, use **Compact database and restart** to reduce the physical file, subject to its backup and free-space checks.
