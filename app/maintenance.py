"""Independent, bounded SQLite retention and verified snapshot backups."""
from __future__ import annotations

from .transmission import NOTICE_COMPLETED, sql_states
from .database_runtime import BUSY_MILLISECONDS, locked

import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import sqlite3
import time
import uuid
from contextlib import nullcontext, closing
import logging
import threading
from . import history_metadata

logger = logging.getLogger('wx_echo.database')
QUERY_SECONDS = 0.25
CLEAN_SECONDS = 10.0
BACKUP_SECONDS = 600.0
STORAGE_CACHE_SECONDS = 60.0
BACKUP_RESERVE_BYTES = 256 * 1024 * 1024
BATCH_SIZE = 50
BATCHES = 100
JOB_PAUSE_SECONDS = 0.2
STALLED_PASSES = 3
CLEAN_TABLES = ('bom_scope_events','bom_announcements','source_catalogue','rfs_incidents',
                'traffic_items','bom_current','alert_state','service_history','transmit_log','events','errors')

DEFAULTS = {"maintenance_enabled": True, "maintenance_history_days": 90,
            "maintenance_log_days": 90, "maintenance_event_days": 30,
            "maintenance_error_days": 30, "maintenance_stale_days": 30,
            "maintenance_backup_keep": 7, "maintenance_backup_days": 30,
            "maintenance_backup_seconds": 600}
TABLES = ("settings", "service_history", "transmit_log", "errors", "events",
          "bom_current", "alert_state", "rfs_incidents", "traffic_items", "history", "rfs_history",
          "source_catalogue", "source_snapshots", "bom_products", "bom_product_aliases", "bom_episodes", "bom_announcements", "bom_scope_events", "notice_catalogue_snapshots")
PENDING = "('queued','deferred','failed','interrupted')"
SCOPE_PROTECTION = ' OR id IN (SELECT history_id FROM bom_scope_events WHERE history_id IS NOT NULL)'
# Keep identity anchors even after stale current records leave the snapshot.
PROTECTED = f"""COALESCE(transmit_status,'') IN {PENDING}
 {SCOPE_PROTECTION}
 OR NOT EXISTS (SELECT 1 FROM service_history n WHERE n.source=service_history.source AND n.external_id=service_history.external_id AND n.id>service_history.id)
 OR (transmit_status IS NOT NULL AND NOT EXISTS (SELECT 1 FROM service_history n WHERE n.source=service_history.source AND n.external_id=service_history.external_id AND n.id>service_history.id AND n.transmit_status IS NOT NULL))
 OR (COALESCE(transmit_status,'') IN {sql_states(NOTICE_COMPLETED)} AND NOT EXISTS (SELECT 1 FROM service_history n WHERE n.source=service_history.source AND n.external_id=service_history.external_id AND n.id>service_history.id AND n.transmit_status IN {sql_states(NOTICE_COMPLETED)}))
 OR EXISTS (SELECT 1 FROM transmit_log t WHERE t.service_history_id=service_history.id AND (t.outcome='submitting' OR json_extract(t.evidence,'$.retry_pending')=1 OR COALESCE(json_extract(t.evidence,'$.repeat_expires_at'),0)>CAST(strftime('%s','now') AS INTEGER)))"""


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def activity(db, stage, **details):
    db.maintenance_activity=dict(stage=stage,updated_at=stamp(),**details)


@contextmanager
def connection(db, *, write=False, operation='maintenance read', budget=None):
    gate = db._lock if write or db.path == ':memory:' else nullcontext()
    evidence = getattr(db, 'contention', None)
    with gate, evidence.operation(operation) if write and evidence else nullcontext():
        conn = db._conn if db.path == ':memory:' else sqlite3.connect(Path(db.path).resolve().as_uri()+"?mode=rw", uri=True, timeout=0.25)
        try:
            conn.execute(f"PRAGMA busy_timeout={min(BUSY_MILLISECONDS, 250)}")
            conn.execute("PRAGMA foreign_keys=ON")
            if budget is not None:
                deadline = time.monotonic()+budget
                conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            yield conn
            if write:
                conn.commit()
        except BaseException:
            if write:
                conn.set_progress_handler(None, 0)
                conn.rollback()
            raise
        finally:
            conn.set_progress_handler(None, 0)
            if db.path != ':memory:':
                conn.close()
            else:
                conn.execute(f'PRAGMA busy_timeout={BUSY_MILLISECONDS}')


def storage(db, *, detailed=True):
    path = Path(db.path)
    with connection(db) as conn:
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        free = conn.execute("PRAGMA freelist_count").fetchone()[0]
        counts = {}; protected = None
        if detailed:
            existing = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            counts = {table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in TABLES if table in existing}
            protection = PROTECTED if 'bom_scope_events' in existing else PROTECTED.replace(SCOPE_PROTECTION,'')
            protected = conn.execute(f"SELECT COUNT(*) FROM service_history WHERE {protection}").fetchone()[0]
    return {"database_bytes": path.stat().st_size if path.is_file() else 0,
            "wal_bytes": Path(str(path)+"-wal").stat().st_size if Path(str(path)+"-wal").is_file() else 0,
            "logical_bytes": pages*page_size, "reusable_bytes": free*page_size,
            "table_counts": counts, "protected_history": protected,
            "free_disk_bytes": shutil.disk_usage(path.parent).free if db.path != ":memory:" else None}


def verify(path, deep=False):
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True)) as conn:
        result = [row[0] for row in conn.execute("PRAGMA integrity_check" if deep else "PRAGMA quick_check")]
        foreign = conn.execute("PRAGMA foreign_key_check").fetchall()
        if result != ["ok"] or foreign:
            raise RuntimeError("Database check failed: " + "; ".join(result) + ("; foreign key violations" if foreign else ""))
        return {"result": "ok", "deep": deep, "checked_at": stamp()}


def backup_created(path):
    try:
        return datetime.strptime(path.name.split('-')[1],'%Y%m%dT%H%M%SZ').replace(tzinfo=timezone.utc).timestamp()
    except (ValueError,IndexError):
        return path.stat().st_mtime


def prune_backups(db, directory, keep, days, protected=None):
    files = sorted((p for p in directory.glob('noticeecho-*.db') if p.is_file() and not p.is_symlink()),
                   key=lambda p:(backup_created(p),p.stat().st_mtime_ns,p.name), reverse=True)
    if protected is None:
        saved = getattr(db,'get_setting',lambda key,default:default)('maintenance_last_backup',{})
        recorded = Path(saved.get('path','')).resolve()
        protected = next((p for p in files if p.resolve()==recorded),None)
        if protected is None:
            for path in files:
                try:
                    verify(path)
                except (OSError,sqlite3.Error,RuntimeError):
                    continue
                protected = path
                break
    cutoff = (datetime.now(timezone.utc)-timedelta(days=days)).timestamp()
    if protected is not None:
        retained = [protected] + [p for p in files if p!=protected and backup_created(p)>=cutoff]
        retained = set(retained[:max(1,keep)])
        for path in files:
            if path not in retained:
                path.unlink()
    for path in directory.glob('noticeecho-*.partial*'):
        if path.is_file() and not path.is_symlink() and path.suffix in ('.partial','.partial-wal','.partial-shm') and backup_created(path)<cutoff:
            path.unlink(missing_ok=True)


def backup(db, keep, *, seconds=None, days=30):
    if db.path == ":memory:":
        return {"status": "unavailable", "reason": "In-memory database"}
    source = Path(db.path).resolve()
    directory = source.parent / (source.name+".backups")
    directory.mkdir(mode=0o700, exist_ok=True)
    activity(db,'pruning backups')
    # Release excess snapshots before checking whether a replacement will fit.
    prune_backups(db,directory,keep,days)
    activity(db,'checking backup space')
    info = storage(db, detailed=False)
    reserve = max(BACKUP_RESERVE_BYTES, info['wal_bytes'])
    required = info['logical_bytes'] + reserve
    if info["free_disk_bytes"] < required:
        raise RuntimeError(f"Insufficient disk space for a verified database backup: need {required} bytes "
                           f"(snapshot plus {reserve} bytes reserve), available {info['free_disk_bytes']} bytes")
    target = directory / ("noticeecho-"+datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")+"-"+uuid.uuid4().hex[:8]+".db")
    temporary = target.with_suffix(".partial")
    started = time.monotonic()
    allowance = BACKUP_SECONDS if seconds is None else seconds
    last_space_check = None
    def progress(status, remaining, total):
        nonlocal last_space_check
        now = time.monotonic()
        activity(db,'backup',remaining_pages=remaining,total_pages=total,
                 elapsed_seconds=round(time.monotonic()-started,3),budget_seconds=allowance,
                 copied_pages=max(0,total-remaining),percent=round(100*(total-remaining)/total,1) if total else None)
        if time.monotonic()-started >= allowance:
            raise TimeoutError(f'Database backup exceeded its {allowance:g}-second time budget; increase Backup time limit or check storage performance')
        if last_space_check is None or now-last_space_check >= 1 or remaining == 0:
            available = shutil.disk_usage(directory).free
            if available < reserve:
                raise RuntimeError(f'Backup stopped to preserve disk space: available {available} bytes, '
                                   f'reserve {reserve} bytes; previous verified backups retained')
            last_space_check = now
    try:
        with connection(db) as src, closing(sqlite3.connect(temporary)) as dest:
            src.backup(dest, pages=256, sleep=0.01, progress=progress)
        temporary.chmod(0o600)
        activity(db,'verifying backup')
        check = verify(temporary)
        temporary.replace(target)
        prune_backups(db,directory,keep,days,protected=target)
        return {"status": "verified", "path": str(target), "bytes": target.stat().st_size, "check": check}
    finally:
        temporary.unlink(missing_ok=True)
        for suffix in ('-wal', '-shm'):
            Path(str(temporary)+suffix).unlink(missing_ok=True)


def clean(db, settings, job=None):
    now = job['cutoff_time'] if job is not None else datetime.now(timezone.utc)
    cutoff = lambda days: (now-timedelta(days=days)).isoformat(timespec="seconds")
    stale = cutoff(settings["maintenance_stale_days"])
    queries = {
        'bom_scope_events': (f"EXISTS (SELECT 1 FROM bom_episodes e WHERE e.id=bom_scope_events.episode_id AND e.state='closed' AND e.closed_at<?) "
                             f"AND NOT EXISTS (SELECT 1 FROM bom_announcements a JOIN service_history h ON h.id=a.history_id WHERE a.episode_id=bom_scope_events.episode_id AND h.transmit_status IN {PENDING})",
                             (cutoff(settings['maintenance_history_days']),)),
        "bom_announcements": (f"created<? AND state NOT IN {PENDING} AND state!='submitting' "
                              "AND EXISTS (SELECT 1 FROM bom_episodes e WHERE e.id=bom_announcements.episode_id AND e.state='closed') "
                              f"AND NOT EXISTS (SELECT 1 FROM service_history h WHERE h.id=bom_announcements.history_id AND h.transmit_status IN {PENDING})",
                              (cutoff(settings["maintenance_history_days"]),)),
        "source_catalogue": (f"present=0 AND missing_polls>=2 AND last_seen<? AND NOT EXISTS "
                             f"(SELECT 1 FROM service_history h WHERE h.source=source_catalogue.source "
                             f"AND (h.external_id=source_catalogue.item_id OR (h.source='traffic' AND "
                             f"substr(h.external_id,instr(h.external_id,':')+1)=substr(source_catalogue.item_id,instr(source_catalogue.item_id,':')+1))) "
                             f"AND h.transmit_status IN {PENDING})", (stale,)),
        "rfs_incidents": (f"missing_polls>=2 AND last_seen<? AND NOT EXISTS (SELECT 1 FROM service_history h WHERE h.source='rfs' AND h.external_id=rfs_incidents.incident_id AND h.transmit_status IN {PENDING})", (stale,)),
        "traffic_items": (f"missing_polls>=2 AND last_seen<? AND NOT EXISTS (SELECT 1 FROM service_history h WHERE h.source='traffic' AND substr(h.external_id,instr(h.external_id,':')+1)=substr(traffic_items.item_id,instr(traffic_items.item_id,':')+1) AND h.transmit_status IN {PENDING})", (stale,)),
        "bom_current": (f"julianday(expires)<julianday(?) AND fetched_at<? AND NOT EXISTS (SELECT 1 FROM service_history h WHERE h.source='bom' AND h.external_id=bom_current.alert_id AND h.transmit_status IN {PENDING})", (stale,stale)),
        "alert_state": (f"julianday(expires)<julianday(?) AND NOT EXISTS (SELECT 1 FROM bom_current b WHERE b.alert_id=alert_state.alert_id) AND NOT EXISTS (SELECT 1 FROM service_history h WHERE h.source='bom' AND h.external_id=alert_state.alert_id AND h.transmit_status IN {PENDING})", (cutoff(2),)),
        "service_history": (f"ts<? AND NOT ({PROTECTED})", (cutoff(settings["maintenance_history_days"]),)),
        "transmit_log": ("ts<? AND outcome!='submitting' AND COALESCE(json_extract(evidence,'$.retry_pending'),0)!=1 AND COALESCE(json_extract(evidence,'$.repeat_expires_at'),0)<? AND NOT EXISTS (SELECT 1 FROM service_history h WHERE h.id=transmit_log.service_history_id) AND NOT EXISTS (SELECT 1 FROM service_history h,json_each(h.delivery_parts) p WHERE json_extract(p.value,'$.log_id')=transmit_log.id OR EXISTS (SELECT 1 FROM json_each(p.value,'$.attempt_ids') a WHERE a.value=transmit_log.id))", (cutoff(settings["maintenance_log_days"]),now.timestamp())),
        "events": ("ts<?", (cutoff(settings["maintenance_event_days"]),)),
        "errors": ("ts<?", (cutoff(settings["maintenance_error_days"]),)),
    }
    # Cheap retention predicates keep recent rows out of the scan budget. Full
    # protection is rechecked inside each write transaction below.
    scans = {
        'bom_scope_events': ('1=1', ()),
        'bom_announcements': ('created<?', (cutoff(settings['maintenance_history_days']),)),
        'source_catalogue': ('present=0 AND missing_polls>=2 AND last_seen<?', (stale,)),
        'rfs_incidents': ('missing_polls>=2 AND last_seen<?', (stale,)),
        'traffic_items': ('missing_polls>=2 AND last_seen<?', (stale,)),
        'bom_current': ('fetched_at<?', (stale,)),
        'alert_state': ('julianday(expires)<julianday(?)', (cutoff(2),)),
        'service_history': ('ts<?', (cutoff(settings['maintenance_history_days']),)),
        'transmit_log': ('ts<?', (cutoff(settings['maintenance_log_days']),)),
        'events': ('ts<?', (cutoff(settings['maintenance_event_days']),)),
        'errors': ('ts<?', (cutoff(settings['maintenance_error_days']),)),
    }
    deleted = {table:0 for table in queries}
    scanned = {table:0 for table in queries}
    batches = {table:0 for table in queries}
    started = time.monotonic()
    saved = getattr(db, 'get_setting', lambda key, default: default)
    cursors = dict(job['cursors']) if job is not None and 'cursors' in job else dict(saved('maintenance_scan_cursors', {}))
    if job is not None and job.pop('reset_cursors',False):cursors={}
    policy={key:settings[key] for key in ('maintenance_history_days','maintenance_log_days',
                                         'maintenance_event_days','maintenance_error_days','maintenance_stale_days')}
    if job is None and saved('maintenance_retention_policy',None)!=policy:
        cursors={}  # A new shorter cutoff must revisit previously skipped IDs.
    sizes = dict(job['batch_sizes']) if job is not None and 'batch_sizes' in job else dict(saved('maintenance_batch_sizes', {}))
    order = list(queries)
    first = job['next_table'] if job is not None and 'next_table' in job else saved('maintenance_next_table', 'service_history')
    offset = order.index(first) if first in order else 0
    waiting = order[offset:]+order[:offset]
    if job is not None:waiting=[table for table in waiting if table not in job['completed']]
    base={key:dict(job.get(key,{})) if job is not None else {} for key in ('scanned','deleted','batches')}
    def cumulative(key):return {table:base[key].get(table,0)+value for table,value in locals_counts[key].items()}
    locals_counts={'scanned':scanned,'deleted':deleted,'batches':batches}
    deferred = []
    # One committed batch per turn prevents an early table monopolising the
    # run. Save the next waiting table as well as each table's row cursor.
    while waiting:
        if time.monotonic()-started >= CLEAN_SECONDS:
            deferred.extend(dict(table=t,reason='Run time budget reached; scan will resume') for t in waiting)
            break
        table = waiting.pop(0)
        where,args = queries[table]
        batch_size = max(1,min(BATCH_SIZE,int(sizes.get(table,BATCH_SIZE))))
        batch_started = time.monotonic()
        activity(db,'cleanup',table=table,deferred=list(deferred),scanned=cumulative('scanned'),
                 deleted=cumulative('deleted'),batches=cumulative('batches'),batch_size=batch_size,phase='scanning',
                 elapsed_seconds=round(time.monotonic()-started,3))
        try:
            with connection(db,budget=QUERY_SECONDS) as conn:
                scan_where,scan_args = scans[table]
                bound=' AND rowid<=?' if job is not None else ''
                args_bound=(job['limits'][table],) if job is not None else ()
                candidates = [r[0] for r in conn.execute(f'SELECT rowid FROM {table} WHERE rowid>?{bound} AND ({scan_where}) ORDER BY rowid LIMIT ?',
                                                        (cursors.get(table,0),*args_bound,*scan_args,batch_size))]
            if not candidates:
                cursors[table] = 0
                if job is not None:job['completed'].add(table)
                continue
            with connection(db,write=True,operation='cleanup '+table,budget=QUERY_SECONDS) as conn:
                activity(db,'cleanup',table=table,deferred=list(deferred),scanned=cumulative('scanned'),
                         deleted=cumulative('deleted'),batches=cumulative('batches'),batch_size=batch_size,phase='deleting')
                marks = ','.join('?' for _ in candidates)
                count = conn.execute(f'DELETE FROM {table} WHERE rowid IN ({marks}) AND ({where})',(*candidates,*args)).rowcount
            cursors[table] = candidates[-1]
        except sqlite3.OperationalError as exc:
            interrupted = getattr(exc,'sqlite_errorcode',0)==sqlite3.SQLITE_INTERRUPT
            if not locked(exc) and not interrupted:
                raise
            if interrupted and batch_size>1:
                sizes[table] = max(1,batch_size//2)
                activity(db,'cleanup',table=table,phase='retrying smaller batch',batch_size=sizes[table],
                         scanned=cumulative('scanned'),deleted=cumulative('deleted'),deferred=list(deferred))
                waiting.insert(0,table)
                continue
            deferred.append(dict(table=table,reason='Busy' if locked(exc) else 'Query time budget reached',
                                 code=getattr(exc,'sqlite_errorname',None)))
            logger.warning('Cleanup deferred: %s',deferred[-1])
            continue
        deleted[table] += count
        if count and table=='bom_scope_events':
            # Removing old scope provenance can release history rows already
            # inspected in an earlier turn of this same run.
            cursors['service_history']=0
            if job is not None:job['completed'].discard('service_history')
            if 'service_history' not in waiting and batches['service_history']<BATCHES:
                waiting.append('service_history')
        if count and table=='service_history':
            # Earlier log turns may have retained attempts linked to history
            # that has only now expired.
            cursors['transmit_log']=0
            if job is not None:job['completed'].discard('transmit_log')
            if 'transmit_log' not in waiting and batches['transmit_log']<BATCHES:
                waiting.append('transmit_log')
        scanned[table] += len(candidates)
        batches[table] += 1
        db.maintenance_totals=dict(getattr(db,'maintenance_totals',{}),scanned=cumulative('scanned'),
                                   deleted=cumulative('deleted'),batches=cumulative('batches'))
        activity(db,'cleanup',table=table,phase='batch committed',batch_size=batch_size,
                 scanned=cumulative('scanned'),deleted=cumulative('deleted'),batches=cumulative('batches'),deferred=list(deferred))
        elapsed = time.monotonic()-batch_started
        if elapsed<QUERY_SECONDS/4:
            sizes[table] = min(BATCH_SIZE,batch_size*2)
        if len(candidates)<batch_size:
            cursors[table] = 0
            if job is not None:job['completed'].add(table)
        elif batches[table]>=BATCHES:
            deferred.append(dict(table=table,reason='Batch limit reached; scan will resume'))
        else:
            waiting.append(table)
        time.sleep(.005)
    next_table = waiting[0] if waiting else deferred[0]['table'] if deferred else 'service_history'
    db.maintenance_activity = dict(stage='cleanup finished',deferred=deferred,cursors=cursors,
                                   scanned=cumulative('scanned'),batches=cumulative('batches'),next_table=next_table,
                                   elapsed_seconds=round(time.monotonic()-started,3))
    if hasattr(db,'set_setting'):
        try:
            db.set_setting('maintenance_scan_cursors',cursors)
            db.set_setting('maintenance_next_table',next_table)
            db.set_setting('maintenance_batch_sizes',sizes)
            db.set_setting('maintenance_retention_policy',policy)
        except sqlite3.Error as exc:
            if not locked(exc):
                raise
            deferred.append(dict(table='settings',reason='Busy; scan progress not fully saved'))
    if job is not None:
        for key in base:job[key]=cumulative(key)
        job.update(cursors=dict(cursors),batch_sizes=dict(sizes),next_table=next_table)

    return deleted


def normalise_history(db, job=None):
    """Resume lossless metadata reduction only after the maintenance backup."""
    cursor = db.get_setting('maintenance_metadata_cursor', 0)
    size=max(1,min(BATCH_SIZE,int(db.get_setting('maintenance_metadata_batch_size',BATCH_SIZE))))
    started = time.monotonic(); changed = 0; saved_bytes = 0
    base_changed=job.get('metadata_changed',0) if job is not None else 0
    base_bytes=job.get('metadata_saved_bytes',0) if job is not None else 0
    while time.monotonic()-started < 5:
        batch_changed=0;batch_bytes=0
        activity(db,'reducing history metadata',cursor=cursor,batch_size=size,changed=base_changed+changed,saved_bytes=base_bytes+saved_bytes)
        try:
            with connection(db, write=True, operation='share history catalogues', budget=QUERY_SECONDS) as conn:
                bound=' AND id<=?' if job is not None else ''
                args=(cursor,job['limits']['service_history'],size) if job is not None else (cursor,size)
                rows = conn.execute('SELECT id,metadata FROM service_history WHERE id>?'+bound+' ORDER BY id LIMIT ?',args).fetchall()
                for identity, text in rows:
                    try:
                        value = json.loads(text or '{}')
                    except (ValueError, TypeError):
                        continue
                    if not isinstance(value, dict):
                        continue
                    reduced = history_metadata.compact(conn, value)
                    if reduced is not value:
                        encoded = json.dumps(reduced)
                        conn.execute('UPDATE service_history SET metadata=? WHERE id=?', (encoded, identity))
                        batch_changed += 1; batch_bytes += len(text.encode())-len(encoded.encode())
                if rows:
                    conn.execute("INSERT INTO settings(key,value) VALUES ('maintenance_metadata_cursor',?) "
                                 'ON CONFLICT(key) DO UPDATE SET value=excluded.value', (json.dumps(rows[-1][0]),))
        except sqlite3.OperationalError as exc:
            if getattr(exc,'sqlite_errorcode',0)==sqlite3.SQLITE_INTERRUPT and size>1:
                size=max(1,size//2)
                db.set_setting('maintenance_metadata_batch_size',size)
                continue
            raise
        changed+=batch_changed;saved_bytes+=batch_bytes
        if rows:cursor=rows[-1][0]
        if job is not None:
            job['metadata_changed']=base_changed+changed;job['metadata_saved_bytes']=base_bytes+saved_bytes
            job['metadata_cursor']=cursor
        db.maintenance_totals=dict(getattr(db,'maintenance_totals',{}),metadata=dict(changed=base_changed+changed,saved_bytes=base_bytes+saved_bytes))
        activity(db,'reducing history metadata',cursor=cursor,batch_size=size,changed=base_changed+changed,saved_bytes=base_bytes+saved_bytes,
                 elapsed_seconds=round(time.monotonic()-started,3))
        if len(rows)<size:
            return dict(changed=changed,saved_bytes=saved_bytes,cursor=cursor,deferred=False,batch_size=size)
        time.sleep(.005)
    return dict(changed=changed,saved_bytes=saved_bytes,cursor=cursor,deferred=True,batch_size=size)



class Maintenance:
    def __init__(self, db):
        self.db = db
        self.task = None
        self.scheduler = None
        self.stopping = asyncio.Event()
        self.running = False
        self.last = db.get_setting("maintenance_last", {})
        self.last_run = db.get_setting("maintenance_last_run", {})
        self.last_backup = db.get_setting("maintenance_last_backup", {})
        self.last_check = db.get_setting("maintenance_last_check", {})
        self._storage_lock = threading.Lock()
        self._storage_cache = None

    def settings(self):
        saved = self.db.all_settings()
        result = DEFAULTS | {key:saved[key] for key in DEFAULTS if key in saved}
        for key in DEFAULTS.keys()-{"maintenance_enabled"}:
            maximum = 3600 if key=='maintenance_backup_seconds' else 100 if key=='maintenance_backup_keep' else 3650
            minimum = 60 if key=='maintenance_backup_seconds' else 1
            result[key] = max(minimum,min(maximum,int(result[key])))
        return result

    def _storage(self, refresh=False):
        with self._storage_lock:
            now = time.monotonic()
            if refresh or self._storage_cache is None or now-self._storage_cache[0]>=STORAGE_CACHE_SECONDS:
                self._storage_cache = (now,storage(self.db) | {'sampled_at':stamp()})
            return dict(self._storage_cache[1])

    def start(self):
        self.scheduler = asyncio.create_task(self._schedule())

    async def _schedule(self):
        while not self.stopping.is_set():
            try:
                settings=await asyncio.to_thread(self.settings)
            except Exception:
                logger.exception('Could not read maintenance schedule; retrying in 60 seconds')
                try:
                    await asyncio.wait_for(self.stopping.wait(), timeout=60)
                except asyncio.TimeoutError:
                    pass
                continue
            if self.stopping.is_set():
                break
            if settings["maintenance_enabled"] and not self.running:
                scheduled = self.last_run
                previous = scheduled.get("finished", "")
                try:
                    elapsed = (datetime.now(timezone.utc)-datetime.fromisoformat(previous)).total_seconds()
                except (ValueError,TypeError):
                    elapsed = float("inf")
                if elapsed >= (86400 if scheduled.get("status")=="success" else 3600):
                    self.trigger("maintenance")
            try:
                await asyncio.wait_for(self.stopping.wait(), timeout=60)
            except asyncio.TimeoutError:
                pass

    def trigger(self, action):
        if action not in ("maintenance","force-maintenance","backup","check","deep-check"):
            raise ValueError("Unknown database maintenance action")
        if self.running:
            raise RuntimeError("Database maintenance is already running")
        if self.stopping.is_set():
            raise RuntimeError("Application is shutting down")
        self.running = True
        self.last = {"action": action, "status": "running", "started": stamp()}
        self.db.maintenance_totals={}
        self.db.maintenance_job_pass=0
        activity(self.db,'starting',action=action)
        self.task = asyncio.create_task(self._run(action))
        return self.last.copy()

    async def _thread(self, function, *args):
        worker=asyncio.create_task(asyncio.to_thread(function,*args))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            # Threads cannot be cancelled: finish before closing SQLite.
            return await worker

    def _record(self,result):
        action=result["action"]
        if result["status"]=="failed":
            self.db.add_error("database","Database "+action+" failed: "+result["error"])
        else:
            self.db.add_event("INFO","Database "+action+" "+('deferred' if result['status']=='deferred' else 'completed'))
        self.db.set_setting("maintenance_last",result)
        if action=="maintenance":
            self.db.set_setting("maintenance_last_run",result)

    async def _run(self, action):
        result=self.last.copy()
        try:
            result.update(await self._thread(self._work,action),status="success")
            if result.get('cleanup', {}).get('deferred'):
                result['status'] = 'deferred'
            if result.get('metadata', {}).get('deferred'):
                result['status'] = 'deferred'
        except Exception as exc:
            result.update(status="failed",error=str(exc))
        result["finished"]=stamp()
        self.last=result
        if action=="maintenance":
            self.last_run=result
        try:
            activity(self.db,'recording maintenance result')
            await self._thread(self._record,result)
        except Exception as exc:
            result.update(status="failed",error=result.get("error","")+"; unable to persist maintenance result: "+str(exc))
            import logging
            logging.getLogger("wx_echo.database").error(result["error"])
        finally:
            self.running=False

    def progress(self):
        """No SQLite, settings reads or database mutex: available during slow SQL."""
        last=dict(self.last)
        try:
            end=datetime.fromisoformat(last['finished']) if not self.running and last.get('finished') else datetime.now(timezone.utc)
            elapsed=(end-datetime.fromisoformat(last['started'])).total_seconds()
        except (KeyError,ValueError,TypeError):
            elapsed=0
        totals=dict(getattr(self.db,'maintenance_totals',{}))
        result=dict(deleted=totals.get('deleted',{}),cleanup={'scanned':totals.get('scanned',{})},
                    metadata=totals.get('metadata',{}))
        result.update({key:last[key] for key in ('deleted','metadata','cleanup') if key in last})
        return dict(running=self.running,action=last.get('action'),status=last.get('status','idle'),
                    pass_number=getattr(self.db,'maintenance_job_pass',0) if self.running else last.get('passes'),
                    elapsed_seconds=max(0,round(elapsed,1)),activity=dict(getattr(self.db,'maintenance_activity',{})),
                    updated_at=stamp(),error=last.get('error'),
                    result=result)

    def _work(self, action):
        settings = self.settings()
        output = {"settings_used":settings}
        activity(self.db,'reading maintenance settings')
        if action == 'force-maintenance':
            directory=Path(self.db.path).resolve().parent / (Path(self.db.path).name+'.backups')
            if self.db.path != ':memory:' and directory.is_dir():
                activity(self.db,'pruning backups')
                prune_backups(self.db,directory,settings['maintenance_backup_keep'],settings['maintenance_backup_days'])
            output['backup_skipped'] = True
            output['check_skipped'] = True
        if action in ("maintenance","backup"):
            self.last_backup = backup(self.db,settings["maintenance_backup_keep"],
                                      seconds=settings['maintenance_backup_seconds'],days=settings['maintenance_backup_days'])
            self.db.set_setting("maintenance_last_backup",self.last_backup)
            output["backup"] = self.last_backup
        if action in ("maintenance","check","deep-check"):
            activity(self.db,'full integrity check' if action=='deep-check' else 'quick integrity check')
            if self.db.path == ":memory:":
                with connection(self.db) as conn:
                    checks=[r[0] for r in conn.execute("PRAGMA integrity_check" if action=="deep-check" else "PRAGMA quick_check")]
                    if checks != ["ok"] or conn.execute("PRAGMA foreign_key_check").fetchall():
                        raise RuntimeError("Database check failed")
                self.last_check={"result":"ok","deep":action=="deep-check","checked_at":stamp()}
            else:
                self.last_check=verify(Path(self.db.path).resolve(),action=="deep-check")
            self.db.set_setting("maintenance_last_check",self.last_check)
            output["check"]=self.last_check
        if action in ("maintenance","force-maintenance"):
            output.update(self._complete(settings,action))
            if output.get('stop_reason'):
                output['storage']=dict(self._storage_cache[1]) if self._storage_cache else storage(self.db,detailed=False)
                return output
            activity(self.db,'checkpoint and optimize')
            with connection(self.db, write=True, operation='checkpoint and optimize', budget=QUERY_SECONDS) as conn:
                output["checkpoint"]=list(conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone())
                conn.execute("PRAGMA optimize")
        activity(self.db,'counting storage and protected history')
        output["storage"]=self._storage(refresh=True)
        activity(self.db,'idle')
        return output

    def _complete(self,settings,action):
        activity(self.db,'capturing maintenance scope')
        with connection(self.db) as conn:
            limits={table:conn.execute(f'SELECT COALESCE(MAX(rowid),0) FROM {table}').fetchone()[0] for table in CLEAN_TABLES}
        job=dict(cutoff_time=datetime.now(timezone.utc),limits=limits,completed=set(),reset_cursors=True)
        cleanup_pending=metadata_pending=True
        cleanup={};metadata={};stalled=0;passes=0;reason=None
        def signature():
            return (tuple(sorted(job['completed'])),sum(job.get('scanned',{}).values()),
                    sum(job.get('deleted',{}).values()),job.get('metadata_cursor',0),
                    job.get('metadata_changed',0),cleanup_pending,metadata_pending)
        while cleanup_pending or metadata_pending:
            if self.stopping.is_set():
                reason='Application shutting down; committed progress saved';break
            before=signature();passes+=1
            self.db.maintenance_job_pass=passes
            stages=('cleanup','metadata') if action=='force-maintenance' else ('metadata','cleanup')
            for stage in stages:
                if self.stopping.is_set():break
                if stage=='cleanup' and cleanup_pending:
                    clean(self.db,settings,job)
                    cleanup=dict(getattr(self.db,'maintenance_activity',{}))
                    cleanup_pending=bool(cleanup.get('deferred')) or len(job['completed'])<len(CLEAN_TABLES)
                elif stage=='metadata' and metadata_pending:
                    try:
                        metadata=normalise_history(self.db,job)
                    except sqlite3.OperationalError as exc:
                        if not locked(exc) and getattr(exc,'sqlite_errorcode',0)!=sqlite3.SQLITE_INTERRUPT:raise
                        metadata=dict(deferred=True,reason='Database busy or query interrupted; retrying')
                    metadata_pending=bool(metadata.get('deferred'))
            if not cleanup_pending and not metadata_pending:break
            stalled=stalled+1 if signature()==before else 0
            if stalled>=STALLED_PASSES:
                reason=f'No progress for {stalled} consecutive passes; database busy or queries repeatedly interrupted';break
            activity(self.db,'between maintenance passes',pass_number=passes,stalled_passes=stalled)
            time.sleep(JOB_PAUSE_SECONDS)
        if reason:
            cleanup=dict(cleanup,deferred=[*cleanup.get('deferred',[]),dict(table='maintenance job',reason=reason)])
        metadata.update(changed=job.get('metadata_changed',0),saved_bytes=job.get('metadata_saved_bytes',0),deferred=metadata_pending)
        return dict(deleted=job.get('deleted',{}),cleanup=cleanup,metadata=metadata,
                    passes=passes,completed_tables=len(job['completed']),scope_captured_at=job['cutoff_time'].isoformat(),
                    stop_reason=reason)

    async def close(self):
        self.stopping.set()
        if self.scheduler:
            await self.scheduler
        if self.task:
            await asyncio.shield(self.task)

    async def status(self):
        try:
            settings=await asyncio.to_thread(self.settings)
            info=await asyncio.to_thread(self._storage)
        except sqlite3.Error as exc:
            settings=DEFAULTS.copy()
            info=dict(error=str(exc), unavailable=True)
        last_run=self.last_run
        next_run=None
        if settings["maintenance_enabled"]:
            try:
                next_run=(datetime.fromisoformat(last_run["finished"])+timedelta(seconds=86400 if last_run.get("status")=="success" else 3600)).isoformat()
            except (KeyError,ValueError,TypeError):
                next_run="Due on startup"
        return {"running":self.running, "settings":settings, "last":self.last,
                "last_run":last_run,"next_run":next_run,
                "last_backup":self.last_backup,"last_check":self.last_check,
                "storage":info,"activity":dict(getattr(self.db,'maintenance_activity',{})),
                "contention":self.db.runtime_status() if hasattr(self.db,'runtime_status') else {}}


def main():
    """Offline operator checks, snapshots and optional compaction."""
    import argparse
    import threading
    from types import SimpleNamespace
    parser=argparse.ArgumentParser(description="NoticeEcho database maintenance")
    parser.add_argument("action", choices=("check","deep-check","backup","compact"))
    parser.add_argument("--database",required=True)
    parser.add_argument("--confirm-stopped",action="store_true",help="Confirm NoticeEcho is stopped before compaction")
    parser.add_argument('--backup-timeout-seconds',type=int,default=600,choices=range(60,3601),metavar='60..3600')
    parser.add_argument('--backup-retention-days',type=int,default=30,choices=range(1,3651),metavar='1..3650')
    args=parser.parse_args()
    path=Path(args.database).resolve()
    if not path.is_file():
        parser.error("Database must already exist")
    if args.action=="compact" and not args.confirm_stopped:
        parser.error("Stop NoticeEcho and supply --confirm-stopped before offline compaction")
    db=SimpleNamespace(path=str(path),_lock=threading.Lock())
    try:
        if args.action in ("check","deep-check"):
            result=verify(path,args.action=="deep-check")
        else:
            result={"backup":backup(db,7,seconds=args.backup_timeout_seconds,days=args.backup_retention_days)}
            if args.action=="compact":
                verify(path,True)
                info=storage(db)
                if info["free_disk_bytes"] < info["logical_bytes"]*3+1024*1024:
                    raise RuntimeError("Insufficient disk space for compaction")
                with connection(db) as conn:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    conn.execute("VACUUM")
                result.update(check=verify(path,True),storage=storage(db))
        print(json.dumps(result,indent=2))
    except (OSError,sqlite3.Error,RuntimeError) as exc:
        parser.exit(1,str(exc)+"\n")


if __name__=="__main__":
    main()
