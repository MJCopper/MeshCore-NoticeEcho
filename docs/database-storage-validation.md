# Database storage recovery validation

Implemented and validated on 26 December 2026. These changes address maintenance being blocked by a fixed 60-second backup limit, repeated large classification catalogues in history and frequent protection/count scans from the database settings page.

Final result: **1,344 tests passed in 52.89 seconds**, with one existing dependency deprecation warning. All **12 browser combinations passed**, and the isolated database audit passed. Changed Python syntax, documentation links and `git diff --check` passed.

Full-suite log: `/tmp/noticeecho-storage-complete-suite.log`. Command:

```sh
UV_CACHE_DIR=/tmp/noticeecho-uv-cache uv run --no-project --with-requirements requirements.txt --with pytest --with pytest-asyncio --with respx pytest
```

## Behaviour

- Backups default to a configurable 600-second copy allowance (60–3600 seconds).
- Expired/excess snapshots are pruned before backup space checks, protecting the recorded last verified snapshot, and again after a new verified snapshot is published. The protected snapshot occupies one count slot. Failed copy/verification does not remove that known-good backup; upfront deletions remain in effect. Filename creation dates prevent copies of old snapshots from resetting their age; expired temporary artifacts are also cleaned up.
- Backup preflight reads storage sizes without recounting history. Detailed settings-page statistics share a 60-second cache across concurrent callers and refresh after maintenance actions.
- New History records reference complete shared catalogue definitions. Existing records are converted after a verified maintenance backup or explicit confirmation of force maintenance, in short transactions of up to 50 records with a five-second allowance and durable resume cursor. History queries reconstruct the original definitions. Message text, decisions, classifications, references, delivery parts/outcomes and IDs are preserved.
- Existing history retention settings are preserved. A 30-day backup limit does not automatically change history retention to 30 days.

## Regression checks

[test_database_storage_recovery.py](../tests/test_database_storage_recovery.py) covers age/count limits, expired last-good preservation on verification failure, stale temporary artifacts, backups exceeding 60 seconds, configurable limits, cheap backup preflight, concurrent cached statistics, lossless metadata sharing, catalogue version separation, rollback, durable bounded resume, restart, restored snapshot evidence and API validation.

The full suite also retains protection/retention, WAL, compaction, failed backups, interrupted work, source polling, BOM scope, delivery recovery and classification tests. One older source-catalogue test used a fixed October date for a supposedly recent record; it now sets that record's age relative to the test date.

## Browser checks

[browser_database_recovery.py](../tests/browser_database_recovery.py) passes **12 combinations**: database settings and worker failure/recovery at 390px/1440px, in dark/light themes. It saves/reloads the 30-day backup age and configurable copy allowance, checks responsive layouts, readiness and worker diagnostics, and requires no JavaScript errors or radio submissions.

Screenshots/results: `/tmp/noticeecho-storage-browser/`. Log: `/tmp/noticeecho-storage-browser.log`.

## Isolated local database trial

The affected installation reported a different database from the locally accessible installation. The following measurements are from an isolated copy of the local database and do not predict exact savings on the affected installation. The source was accessed read-only; the source application/settings were not modified.

The trial created and verified a backup, converted old metadata, reconstructed every historical catalogue and compared semantic SHA-256 checksums of complete history records before deletion. All history values matched. Other existing data tables also matched before retention; existing settings were preserved.

| Measurement | Result |
|---|---:|
| History records before reduction | 46,860 |
| Existing metadata records reduced | 43,747 |
| Distinct complete catalogue snapshots retained | 8 |
| Repeated metadata bytes saved | 320,450,083 (about 306 MiB) |
| Bounded conversion passes | 5 |
| Reusable pages after metadata reduction | 289,075,200 bytes |

A separate retention trial **on that copy only** used 30-day History/log retention and then performed offline compaction:

| Measurement | Result |
|---|---:|
| History records removed under existing protection rules | 16,874 |
| History records remaining | 29,986 |
| Required identity/delivery anchors retained | All 18,252 |
| Logical database before reduction | 644,468,736 bytes (about 615 MiB) |
| Database after reduction, retention and offline compaction | 285,573,120 bytes (about 272 MiB) |
| Full integrity check | OK |

Old closed-episode BOM scope records remain eligible for their existing retention rules; these are distinct from permanent identity/pending-delivery anchors. No pending work or required identity anchor was removed. No radio messages were sent or reprocessed.

Audit log: `/tmp/noticeecho-storage-audit-final.log`. Detailed audit: `/tmp/noticeecho-storage-audit-3yux0vl0/audit.json`.

The running installation was not restarted, migrated or purged. Deployment and the next successful maintenance run are required to apply these changes there. Space released by metadata reduction/deletion becomes reusable inside SQLite; reducing the physical file requires the documented offline compaction procedure.

## Follow-up: backup space preflight

The affected installation subsequently reported an 862,343,168-byte database and 1,639,718,912 bytes free. The old two-copy preflight rejected this despite room for one snapshot and a reserve. The revised requirement is **1,130,778,624 bytes** for those figures: one logical database plus 256 MiB. A larger existing WAL raises the reserve. Live free-space checks stop copying before consuming the reserve, and failed copies retain old backups and remove partial files.

Regression tests exercise the reported capacity, a larger-WAL reserve, insufficient preflight space and a free-space drop during copying. This change does not bypass backup verification, change retention or perform a purge on the affected installation.

Follow-up validation: **all 1,347 tests passed** (exit code 0), using locally cached test dependencies after package-index access stalled. Log: `/tmp/noticeecho-backup-space-cached-suite.log`. Changed Python syntax and `git diff --check` also passed.

## Follow-up: upfront backup retention

Backup retention now runs before space preflight, so an installation with 30 snapshots and a limit of seven releases excess files before attempting a replacement. The recorded verified snapshot is protected (even if older than the newest set); absent that record, the newest verifiable snapshot is protected. No snapshot files are removed upfront if none can be verified. Expired partial artifacts are cleaned upfront. A second retention pass after publication keeps the final snapshot count within the limit. Tests cover 30-to-seven pruning before the free-space check, preservation of an older recorded verified backup and copy/verification failures.

Validation: **1,349 tests passed** in 56.34 seconds using cached dependencies (dependency deprecation warnings were emitted). Log: `/tmp/noticeecho-upfront-backups-tests.log`. `git diff --check` passed. No backups or database records on the affected installation were changed during implementation.

## Force maintenance / purge

Settings → Database Maintenance now provides an explicit confirmed action that skips creating an initial backup. Backup retention runs first. Force maintenance now skips the initial integrity scan for slow storage; normal maintenance and separate check actions retain their checks. Saved retention settings, required delivery/identity protections, bounded batches and resume cursors apply. Repeated metadata is reduced after deletion, and a passive checkpoint/optimization follows. The result records `backup_skipped: true` and `check_skipped: true`; daily scheduled maintenance still requires a backup. The settings page displays deletion counts from the most recent force action. This action makes database pages reusable and does not perform live compaction.

[test_force_maintenance.py](../tests/test_force_maintenance.py) verifies API confirmation, no backup call, saved limits, protected anchors/pending delivery, preservation of the verified backup, early backup pruning, skipped Force scans and unchanged normal backup/check policy. Browser checks exercise both cancellation (no action) and acceptance, with no radio sends.

Validation: **1,354 tests passed** in 56.59 seconds with cached dependencies and dependency deprecation warnings. All **12 browser combinations passed**, with zero JavaScript errors/radio submissions. Logs: `/tmp/noticeecho-force-maintenance-suite.log`, `/tmp/noticeecho-force-maintenance-browser.log`. Screenshots: `/tmp/noticeecho-force-maintenance-browser/`. Changed Python syntax and `git diff --check` passed. The affected installation was not purged during implementation.
