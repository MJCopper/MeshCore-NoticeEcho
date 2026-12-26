# Live maintenance progress

Validation: **1,376 tests passed in 71.16 seconds**, with dependency deprecation warnings from the cached test toolchain. The live panel passed **four browser layouts / 12 stage checks**, and **four real supervised compaction/restart browser cycles** passed. There were zero JavaScript errors, horizontal overflow or radio submissions. Changed Python syntax, documentation links and `git diff --check` passed.

Logs: `/tmp/noticeecho-live-progress-complete-suite.log`, `/tmp/noticeecho-live-progress-render-browser.log`, `/tmp/noticeecho-live-progress-complete-browser.log`. Live-panel screenshots: `/tmp/noticeecho-live-progress-browser-g0sfz2c3/`. Real compaction artifacts: `/tmp/noticeecho-page-compaction-browser-htrox1wg/`.

The Database Maintenance page now has a dedicated live panel, refreshed once per second. It shows the current action/stage, elapsed time, current table and batch, scanned/deleted candidate counts, committed metadata reduction, backup copy percentage/pages, deferred reasons and age of the last progress update. Completed totals remain visible across stages. The larger table/storage/protection summary keeps its existing cached cadence.

## Database-independent telemetry

`GET /troubleshoot/database/progress` reads worker memory without settings queries, SQLite or the application database mutex, and returns `Cache-Control: no-store`. The browser permits one progress request at a time, aborts after five seconds and retries. Failed connections show a reconnect/retry message. Counters count committed batches, not rolled-back attempts. Backup percentage is based on the current SQLite copy's total/remaining pages. No overall completion percentage or estimated finish time is invented for retention, integrity checks or VACUUM.

## Offline compaction

After the web-server child exits, the supervisor temporarily binds a read-only progress listener on the same host/port. It serves progress, compaction status and liveness from memory while SQLite remains offline. Readiness, normal pages and POST actions return 503. Backup page metrics are forwarded through throttled job-state updates. The listener closes before application restart; responses identify the offline listener so completion is only reported as a restart when the actual app returns. Connection gaps can occur during handover and shutdown; the existing transmission drain can take up to 120 seconds before this listener starts.

## Validation

[test_maintenance_live_progress.py](../tests/test_maintenance_live_progress.py) verifies no SQLite/settings/count queries in the live endpoint, committed totals surviving stage changes, stopped elapsed clocks, readable progress during a deliberately slow health check, actual backup page percentages, and a read-only offline listener that opens neither SQLite nor progress files when using the supervisor memory snapshot. Requests to pages/actions are refused while offline; health and progress remain available.

[browser_maintenance_live.py](../tests/browser_maintenance_live.py) uses controlled worker-memory snapshots to check cleanup counts/deferred reasons, backup percentage/page counts/bar visibility and metadata reduction in dark/light themes at 390px/1440px. [browser_page_compaction.py](../tests/browser_page_compaction.py) separately performs real supervised compaction/restart cycles with all sources/radio disabled. No horizontal overflow, JavaScript errors or radio submissions are allowed.

All databases and servers used for validation are temporary. No maintenance or compaction was initiated on the affected installation.
