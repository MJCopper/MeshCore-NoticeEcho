# Database maintenance

NoticeEcho runs daily maintenance independently of BOM, RFS and Traffic polling. The first run is due on startup if no completed schedule is recorded, then every 24 hours after successful completion. Failed or deferred runs retry after one hour. Disabling scheduled maintenance does not disable explicit operator actions.

On **Settings → Database Maintenance**, configure retention, inspect storage and table counts, run maintenance, create a backup, or run quick/full integrity checks. Actions run in a worker thread with one action at a time; shutdown waits for active work before closing SQLite. No action fetches feeds, reprocesses notices or transmits messages.

**Force maintenance / purge** is an explicit emergency action for when a new backup cannot be created. It asks for confirmation, prunes backups to saved age/count limits while preserving the last verified snapshot, checks database health, and deletes eligible records using the saved retention settings. It then reduces repeated metadata, checkpoints and optimizes without creating a new backup or requiring backup free space. Protected delivery records and identity anchors still remain. The API requires `confirm_purge: true` with action `force-maintenance`; cancelling the browser confirmation sends no request. The result records `backup_skipped: true` and deletion counts. It does not change the daily schedule into a no-backup policy.

Force cleanup uses the same bounded transactions and resume cursors as normal maintenance. Deferred work can be resumed by running the action again. It may retain protected records beyond retention. Deletion makes space reusable within SQLite and does not physically shrink the database; offline compaction remains separate. Purged records may be absent from the last backup, so this action can permanently remove their only copy.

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

Normal maintenance creates and verifies a consistent SQLite snapshot before modifying retained history or deleting notice data. Backup-file retention runs first to release space; backup or health-check failure stops history conversion and notice cleanup. Deletes commit in batches of up to 50 candidates, up to 100 batches per table, with a ten-second cleanup budget. Candidate scans first exclude records newer than retention. Each batch recomputes protection against current delivery state. Scan cursors are saved so subsequent runs progress past protected records. A busy or interrupted batch rolls back and is deferred; previously committed batches remain committed.

After backup and health checks, maintenance also reduces repeated history metadata in batches of 50 records, with a five-second run budget and a durable cursor. Complete classification catalogue definitions are stored once in `notice_catalogue_snapshots`, identified by a content hash. Each History record keeps its exact selection/classification decision, catalogue version/provenance and snapshot reference. History queries reconstruct the original catalogue. New records use shared storage immediately; existing records are converted after the maintenance backup, or after explicit confirmation of force maintenance. Conversion changes no transmitted text, reference, outcome, part evidence or History ID, and can reduce protected records without deleting them. Incomplete conversion is deferred and resumes on the next scheduled run. Backups include all shared definitions; they are not pruned separately from history.

Maintenance writes share the application's database mutex. Individual cleanup queries use a 250ms execution budget and a 250ms SQLite busy timeout. These limits bound SQLite work and contention waits; they cannot interrupt blocked operating-system or network-filesystem I/O. New indexes support protected-history and pending-provider lookups. The stage, deferred work and batch duration are available in database diagnostics.

History protection retains queued, deferred, failed and interrupted delivery records, the latest decision, latest broadcast and latest completed/potentially delivered broadcast for each service/provider ID, plus records involved in submission, pending uncertainty retry or active repeat tracking. These identity anchors support duplicate suppression and closure notices even after old current records are removed. Transmission logs linked to retained history are preserved, including legacy JSON attempt/log ID links. Unlinked submissions, pending retries and active repeat windows are also protected.

RFS and Traffic records are eligible for removal only after two successful-feed absence observations and the stale grace period. Failed/missing feeds do not establish absence. Related Traffic feed copies with pending delivery are protected together. BOM snapshots require a parseable expiry older than the grace period and an old fetch timestamp; unknown expiries remain. BOM state is removed only after 48 hours beyond expiry and when neither a retained current record nor pending delivery requires it.

Settings, feed health, migration markers, classification backups, troubleshooting jobs and legacy migration backup tables are not pruned. Legacy history tables do not receive new normal service records. Storage figures distinguish database size, WAL size, logical pages, reusable pages and free disk space. Reusable SQLite pages are available for subsequent writes without compaction.

## Backups and recovery

Snapshots are written beside the database in `<database filename>.backups/`. New snapshots use temporary files, SQLite's online backup API, quick and foreign-key checks, restrictive file permissions and atomic publication. Backup retention runs before copying and again after successful verification. The recorded last verified snapshot is protected upfront; if unavailable, the newest snapshot that passes verification is protected. If none can be verified, existing snapshot files are left intact until a replacement succeeds. The UI shows the verified path and timestamp. Snapshots contain complete settings, including connection secrets, and history; retain their restricted permissions.

Online copying reports page progress and aborts after the configured budget when the backup API next reports progress, including lock retries. The default is ten minutes, allowing larger databases and slower disks to finish. Backup preflight reads page/disk sizes without recounting History or evaluating protection. Connections are explicitly closed and temporary database/WAL/SHM files are cleaned up. An interrupted copy does not replace the protected verified snapshot; earlier upfront pruning remains in effect. Integrity checks and publication follow a completed copy. Rotation uses the creation timestamp in the backup filename, so copying an old backup does not extend its lifetime; stale temporary backup artifacts beyond the age limit are also removed upfront. Retention never deletes the active database or its WAL/SHM files.

Backup space preflight requires one full logical snapshot plus a reserve of at least 256 MiB (or the current WAL size, if larger), rather than two full database copies. Free space is checked at the first copy callback, about once per second during copying, and at completion. A drop below the reserve aborts the new copy, removes its partial files and retains existing verified backups. This protects against other disk activity; it cannot prevent every concurrent filesystem write race. Offline compaction retains its separate, larger space requirement.

The database settings page samples detailed storage/count/protection statistics at most once per minute, sharing the result between concurrent requests. A completed maintenance/check/backup action refreshes the sample. Radio and source worker diagnostics remain live. This avoids a full protection scan on every ten-second page refresh.

Copy verified snapshots to separate storage to protect against loss of the device or volume. Backups beside the database protect against application mistakes, not loss of that storage. Restore with NoticeEcho stopped: preserve the existing database and its WAL/SHM files, replace the database with the chosen verified snapshot, remove the old database's WAL/SHM files from the active location, then restart. Do not combine a restored database with an unrelated WAL.

For the standard Docker Compose configuration, a verified live backup can be created with:

```bash
docker compose exec -T notice-echo python -m app.maintenance backup --database /data/noticeecho.db
```

Use the active database path shown on Troubleshoot when your configuration differs. Native installations can run the same module with their installed Python environment.

The CLI defaults to a 600-second copy budget and 30-day maximum snapshot age. Override these with `--backup-timeout-seconds 900` or `--backup-retention-days 30` when needed; the CLI retains its seven-snapshot count cap. Scheduled/manual web actions use the saved database maintenance settings.

## Health checks and compaction

Daily maintenance performs quick and foreign-key checks, a passive WAL checkpoint and `PRAGMA optimize`. SQLite's automatic WAL checkpoints remain enabled. A busy passive checkpoint is reported and can finish on a subsequent run; it does not force readers or writers to wait.

Full integrity checks are available under **Settings → Database Maintenance**. Compaction is deliberately offline and never scheduled or exposed as a live web action. Use it only when reusable space warrants reclaiming disk space. Stop NoticeEcho first; the command creates a verified backup, checks available disk space, compacts and verifies the result. It requires explicit confirmation that the application is stopped.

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
