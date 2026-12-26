# Supervised page compaction validation

The Database Maintenance page can request a confirmed stop–backup–compact–verify–restart operation. The standard `python -m app.main` entrypoint now supervises the Uvicorn child; the Docker command is unchanged. [Operation and limitations](database-maintenance.md) describe the offline interval, space requirements and unsupported direct-Uvicorn mode.

Final validation: **1,366 tests passed in 69.34 seconds**, with dependency deprecation warnings from the cached test toolchain. All **four real supervised browser compaction cycles** and **12 existing maintenance/worker browser checks** passed, with zero JavaScript errors or radio submissions. Changed Python syntax, documentation links and `git diff --check` passed. Validation was performed on Linux; Windows execution was not tested on a Windows host.

Logs: `/tmp/noticeecho-compaction-final-suite.log`, `/tmp/noticeecho-page-compaction-browser-complete.log`, `/tmp/noticeecho-compaction-existing-browser.log`. Compaction browser screenshots/results: `/tmp/noticeecho-page-compaction-browser-_rcudbu5/`. The first browser cycle reclaimed 1,040,384 bytes while retaining the exact notice text and custom table data; subsequent cycles successfully restarted with no additional space to reclaim.

## Verification

[test_page_compaction.py](../tests/test_page_compaction.py) checks:

- Offline compaction reclaims unused pages while retaining exact recorded message text and application/custom table rows, and produces a verified backup.
- Backup failure, insufficient space and an external writer prevent VACUUM.
- The API requires explicit confirmation and refuses unsupported startup, concurrent maintenance and duplicate requests.
- Pending compaction gates ordinary page/API access while retaining database-independent status/liveness.
- Partial request publication is removed on disk-write failure; malformed control JSON is tolerated.
- Missing or unsuccessful shutdown acknowledgement prevents compaction and restarts the child.
- Real subprocess servers complete an HTTP-initiated restart; server PIDs change after successful compaction and after a failed integrity check. The failed check preserves notice data and returns an error after restart.

## Browser workflow

[browser_page_compaction.py](../tests/browser_page_compaction.py) runs a real supervised server with all sources, radio and scheduled maintenance disabled, using a temporary database. Chromium exercises dark/light themes at 390px/1440px widths. Each combination cancels the confirmation (no job), then accepts it, waits across the offline interval, verifies a changed server PID and a verified backup, and captures the completion/space report. Repeated requests must display their own job result rather than a previous success. No JavaScript errors, horizontal overflow or radio submissions are permitted. Notice text remains exact.

The existing database settings/worker recovery browser script also remains part of validation, including force-purge confirmation and maintenance settings.

## Scope

These checks use temporary databases and local loopback HTTP servers. No running installation was restarted or compacted. RF delivery was disabled. SQLite's exclusive access protects against active external writers; the application assumes one installation per database. A saved backup is retained on failure, and no automatic restore is performed. Job sidecar files survive the web-server restart.
