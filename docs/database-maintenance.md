# Database maintenance

NoticeEcho runs daily maintenance independently of BOM, RFS and Traffic polling. The first run is due on startup if no completed schedule is recorded, then every 24 hours after successful completion. Failed or deferred runs retry after one hour. Disabling scheduled maintenance does not disable explicit operator actions.

On **Settings → Database Maintenance**, configure retention, inspect storage and table counts, run maintenance, create a backup, or run quick/full integrity checks. Actions run in a worker thread with one action at a time; shutdown waits for active work before closing SQLite. No action fetches feeds, reprocesses notices or transmits messages.

**Force maintenance / purge** is an explicit emergency action for when a new backup cannot be created. It asks for confirmation, prunes backups to saved age/count limits while preserving the last verified snapshot, skips the initial integrity scan, and deletes eligible records using the saved retention settings. It then reduces repeated metadata, checkpoints and optimizes without creating a new backup or requiring backup free space. Protected delivery records and identity anchors still remain. The API requires `confirm_purge: true` with action `force-maintenance`; cancelling the browser confirmation sends no request. The result records `backup_skipped: true`, `check_skipped: true` and deletion counts. Skipping the scan avoids reading the entire database before a purge on slow storage such as a Raspberry Pi SD card. It does not certify database health or update the last successful check; run **Quick health check** separately when needed. Backup pruning may still verify an existing snapshot if the recorded last verified backup is unavailable. It does not change the daily schedule into a no-backup policy.

Force cleanup uses the same complete-job loop, bounded transactions and resume cursors as normal maintenance. Short pass limits cause an automatic pause and another pass, rather than ending the job. A job stops as deferred only for shutdown or repeated lack of progress; after resolving the cause, rerun it to resume remaining work. It may retain protected records beyond retention. Deletion makes space reusable within SQLite and does not physically shrink the database; offline compaction remains separate. Purged records may be absent from the last backup, so this action can permanently remove their only copy.

| Setting | Default |
| --- | --- |
| History | 90 days |
| Transmission logs | 90 days |
| Events | 30 days |
| Errors | 30 days |
| Stale notice grace period | 30 days |
| Verified backups to retain | 7 |
| Maximum backup age | 30 days |
| Backup copy time limit | 600 seconds |

Retention accepts 1–3650 days, the backup count accepts 1–100 snapshots and the backup copy time limit accepts 60–3600 seconds. The count and age limits both apply: expired/excess snapshots are removed before backup space preflight. The last verified snapshot is protected regardless of age and occupies one retention slot. If that recorded snapshot is older than the newest retained set, the other slots hold the newest eligible snapshots. Failed copies do not undo this upfront pruning, but preserve the protected snapshot. Protected records can remain longer than the configured history retention. Existing history retention choices are preserved on upgrade.

## Protection and cleanup

Scheduled maintenance, Run maintenance now and Force maintenance / purge now continue automatically through bounded passes until their captured work is complete. Normal maintenance creates one verified backup for the whole job; Force still skips it. The settings/cutoff time and per-table record-ID limits are captured once after initial checks. New arrivals beyond that range wait for a later job, so ongoing polling cannot keep a job open forever. Current protection/presence rules are rechecked at every deletion. Completed tables are skipped in later passes unless a dependency releases more eligible rows. Passes pause for 0.2 seconds, with database locks released, so normal service activity can proceed. Three consecutive passes with no forward progress stop the job with an explicit reason; shutdown also stops between bounded work units. The page may be closed without cancelling the worker. Final deletion/metadata counts are cumulative across all passes, and live progress shows the pass number.

Normal maintenance creates and verifies a consistent SQLite snapshot before modifying retained history or deleting notice data. Backup-file retention runs first to release space; backup or health-check failure stops history conversion and notice cleanup. Deletes commit in batches of up to 50 candidates, up to 100 successful batches per table per pass, with a ten-second cleanup pass budget. Tables take one batch per turn; the next waiting table and per-table row cursors are saved so slow early tables cannot repeatedly starve History. Query interruptions retry smaller batches, down to one candidate, without advancing the cursor or weakening protection. Fast successful batches can grow back toward 50 candidates. Removing scope evidence or History revisits dependent History/log candidates within the remaining budget. Candidate scans first exclude records newer than retention. Each batch recomputes protection against current delivery state. Scan cursors are saved between passes so the same job progresses past protected records. Running jobs also retain cursors in memory if saving a cursor is temporarily busy. Each new job starts a fresh scan of its captured record range. A busy or interrupted batch rolls back and is deferred; previously committed batches remain committed.

After its initial steps (backup and health checks for normal maintenance), maintenance also reduces repeated history metadata in batches of 50 records, with a five-second pass budget and a durable cursor. Complete classification catalogue definitions are stored once in `notice_catalogue_snapshots`, identified by a content hash. Each History record keeps its exact selection/classification decision, catalogue version/provenance and snapshot reference. History queries reconstruct the original catalogue. New records use shared storage immediately; existing records are converted after the maintenance backup, or after explicit confirmation of force maintenance. Conversion changes no transmitted text, reference, outcome, part evidence or History ID, and can reduce protected records without deleting them. Metadata conversion also retries smaller batches on query interruption; only committed changes count toward the reported reduction. Incomplete conversion continues in the next pass of the same job. Backups include all shared definitions; they are not pruned separately from history.

Maintenance writes share the application's database mutex. Individual cleanup queries use a 250ms execution budget and a 250ms SQLite busy timeout. These limits bound SQLite work and contention waits; they cannot interrupt blocked operating-system or network-filesystem I/O. New indexes support protected-history and pending-provider lookups. The stage, deferred work and batch duration are available in database diagnostics. The page also shows the actual retention settings used by the last action, deferred table/reason details and committed metadata reduction counts/bytes. Deferred now means the complete job stopped for shutdown or repeated lack of progress; check the reason before rerunning. Pass limits alone do not defer the job. Lowering retention requires saving settings first, and physical file size only falls after compaction.

History protection retains queued, deferred, failed and interrupted delivery records, the latest decision, latest broadcast and latest completed/potentially delivered broadcast for each service/provider ID, plus records involved in submission, pending uncertainty retry or active repeat tracking. These identity anchors support duplicate suppression and closure notices even after old current records are removed. Transmission logs linked to retained history are preserved, including legacy JSON attempt/log ID links. Unlinked submissions, pending retries and active repeat windows are also protected.

RFS and Traffic records are eligible for removal only after two successful-feed absence observations and the stale grace period. Failed/missing feeds do not establish absence. Related Traffic feed copies with pending delivery are protected together. BOM snapshots require a parseable expiry older than the grace period and an old fetch timestamp; unknown expiries remain. BOM state is removed only after 48 hours beyond expiry and when neither a retained current record nor pending delivery requires it.

Settings, feed health, migration markers, classification backups, troubleshooting jobs and legacy migration backup tables are not pruned. Legacy history tables do not receive new normal service records. Storage figures distinguish database size, WAL size, logical pages, reusable pages and free disk space. Reusable SQLite pages are available for subsequent writes without compaction.

## Backups and recovery

Snapshots are written beside the database in `<database filename>.backups/`. New snapshots use temporary files, SQLite's online backup API, quick and foreign-key checks, restrictive file permissions and atomic publication. Backup retention runs before copying and again after successful verification. The recorded last verified snapshot is protected upfront; if unavailable, the newest snapshot that passes verification is protected. If none can be verified, existing snapshot files are left intact until a replacement succeeds. The UI shows the verified path and timestamp. Snapshots contain complete settings, including connection secrets, and history; retain their restricted permissions.

Online copying reports page progress and aborts after the configured budget when the backup API next reports progress, including lock retries. The default is ten minutes, allowing larger databases and slower disks to finish. Backup preflight reads page/disk sizes without recounting History or evaluating protection. Connections are explicitly closed and temporary database/WAL/SHM files are cleaned up. An interrupted copy does not replace the protected verified snapshot; earlier upfront pruning remains in effect. Integrity checks and publication follow a completed copy. Rotation uses the creation timestamp in the backup filename, so copying an old backup does not extend its lifetime; stale temporary backup artifacts beyond the age limit are also removed upfront. Retention never deletes the active database or its WAL/SHM files.

Backup space preflight requires one full logical snapshot plus a reserve of at least 256 MiB (or the current WAL size, if larger), rather than two full database copies. Free space is checked at the first copy callback, about once per second during copying, and at completion. A drop below the reserve aborts the new copy, removes its partial files and retains existing verified backups. This protects against other disk activity; it cannot prevent every concurrent filesystem write race. Offline compaction retains its separate, larger space requirement.

The database settings page samples detailed storage/count/protection statistics at most once per minute, sharing the result between concurrent requests. A completed maintenance/check/backup action refreshes the sample. Radio and source worker diagnostics remain live. This avoids a full protection scan on every ten-second page refresh.

The **Live maintenance progress** panel refreshes once per second through `/troubleshoot/database/progress`, which reads in-memory snapshots without SQLite, settings reads or the database mutex. It reports action/stage, elapsed time, current table/phase/batch size, committed scanned/deleted counts per table, metadata records/bytes reduced, deferred reasons and age of the last progress update. Counts remain visible across stages. Backup copying reports SQLite page progress and a copy percentage; checks and VACUUM report stage and elapsed time, without an invented overall percentage or ETA. Browser progress requests time out after five seconds and retry without accumulating requests. Detailed storage figures keep their separate cached refresh cadence.

Copy verified snapshots to separate storage to protect against loss of the device or volume. Backups beside the database protect against application mistakes, not loss of that storage. Restore with NoticeEcho stopped: preserve the existing database and its WAL/SHM files, replace the database with the chosen verified snapshot, remove the old database's WAL/SHM files from the active location, then restart. Do not combine a restored database with an unrelated WAL.

For the standard Docker Compose configuration, a verified live backup can be created with:

```bash
docker compose exec -T notice-echo python -m app.maintenance backup --database /data/noticeecho.db
```

Use the active database path shown on Troubleshoot when your configuration differs. Native installations can run the same module with their installed Python environment.

The CLI defaults to a 600-second copy budget and 30-day maximum snapshot age. Override these with `--backup-timeout-seconds 900` or `--backup-retention-days 30` when needed; the CLI retains its seven-snapshot count cap. Scheduled/manual web actions use the saved database maintenance settings.

## Health checks and compaction

Daily maintenance performs quick and foreign-key checks, a passive WAL checkpoint and `PRAGMA optimize`. SQLite's automatic WAL checkpoints remain enabled. A busy passive checkpoint is reported and can finish on a subsequent run; it does not force readers or writers to wait.

Full integrity checks are available under **Settings → Database Maintenance**. **Compact database and restart** initiates offline compaction from that page, with explicit confirmation. It requires the standard `python -m app.main` entrypoint (used by the supplied Docker image); an external supervisor remains alive while the web-server child is stopped. Direct `uvicorn app.main:app` launches keep the command-line procedure below and show the page action as unavailable. In-memory databases do not support compaction.

The page refuses a request during maintenance or troubleshooting. Once accepted, ordinary web/database actions return 503, the daily maintenance scheduler is held, and the web server shuts down gracefully. Pollers stop and queued/active transmissions have up to 120 seconds to finish. The database connection closes before a shutdown acknowledgement is written. The supervisor waits for process exit and that acknowledgement before touching SQLite; missing/failed acknowledgement aborts compaction and restarts the server.

While the server is offline, the supervisor checks full integrity, creates/verifies a backup using saved retention/time limits, and checks compaction disk space. It then obtains exclusive SQLite access, truncates the WAL through SQLite, runs `VACUUM`, and verifies integrity again. It never manually deletes the active database's WAL/SHM files or replaces the database file. Compaction currently requires three logical database sizes plus 1 MiB free **after** creating the backup. If backup, health, space or locking checks fail, compaction stops and the supervisor restarts the server with an error result; a newly verified backup path is saved before later checks.

Brief disconnects can occur during server handover. While the main app is stopped, a read-only supervisor HTTP listener serves compaction status, live progress and liveness on the same address/port, using in-memory snapshots without opening SQLite. Readiness, normal pages and all POST actions return 503. It reports integrity-check, backup/copy, compaction and verification stages while the database stays offline. The listener closes before the application restarts; the page reconnects and displays before/after sizes or the failure reason. A progress-server response is explicitly marked offline so it cannot be mistaken for a restarted application. Job state is stored beside the database in `.compaction-status.json`; a pending `.compaction-request.json`, shutdown acknowledgement and `.supervisor.lock` support coordination. Only one supervisor can own a database. An interrupted job is marked failed on the next supervisor start rather than automatically replayed. The normal Docker restart policy still handles unexpected child failure. Liveness remains available through the progress listener; brief handover gaps and shutdown waits can still affect probes. Readiness remains unavailable while the database is offline, so external systems must allow this maintenance window.

Use compaction only when reusable space warrants reclaiming disk space. Keep other installations/database users away from the same database, and allow the operation to finish before stopping or redeploying the container. The supervisor does not automatically restore a backup over a failed integrity check. No compaction is scheduled automatically. The standalone CLI remains available with NoticeEcho stopped; it requires an explicit stopped assertion:

For standard Docker Compose:

```bash
docker compose stop notice-echo
docker compose run --rm --no-deps --entrypoint python notice-echo -m app.maintenance compact --database /data/noticeecho.db --confirm-stopped
docker compose start notice-echo
```

For native installations, stop the service and run:

```bash
python -m app.maintenance compact --database /path/to/noticeecho.db --confirm-stopped
```

The confirmation flag is an operator assertion, not automatic detection of every other process using SQLite. Keep other database users stopped during compaction. Health-check CLI commands are `check` and `deep-check`, with the same `--database` argument. Full check and compaction failures return a nonzero exit code.

See [implementation validation](database-maintenance-audit.md).

For polling recovery, readiness and database lock diagnostics, see [database lock recovery](database-lock-recovery.md).

See [storage recovery validation](database-storage-validation.md) for backup timeout/age tests, historical evidence preservation and an isolated database reduction trial.

The shared source catalogue is included in backups and table counts. Absent catalogue entries become eligible for stale-notice cleanup after two successful missing snapshots and the configured grace period since last observation. Pending deliveries are protected; display filtering never deletes records. See [current items](current-items.md).

BOM episode/product identity and reference counters are retained to prevent reference reuse. Closed-episode announcement records follow History retention while pending or recoverable work remains protected. All episode tables are included in verified backups. See [BOM episodes](bom-episodes.md).

See [page compaction validation](page-compaction-validation.md) for supervised restart and browser tests.

See [live progress validation](maintenance-live-progress-validation.md) for database-independent telemetry and offline progress listener tests.

See [complete maintenance job validation](complete-maintenance-validation.md) for single-backup catch-up, fixed-scope and no-progress tests.
