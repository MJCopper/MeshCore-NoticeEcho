"""A maintenance job drains bounded passes using a single backup and fixed scope."""
from unittest.mock import patch
import pytest

from app import maintenance
from test_maintenance import db,history,sql


@pytest.mark.asyncio
@pytest.mark.parametrize('action',['maintenance','force-maintenance'])
async def test_one_job_finishes_many_short_passes_and_preserves_protected(db,monkeypatch,action):
    for _ in range(15):history(db)
    pending=history(db,identity='pending',status='failed')
    monkeypatch.setattr(maintenance,'BATCH_SIZE',2)
    monkeypatch.setattr(maintenance,'BATCHES',2)
    monkeypatch.setattr(maintenance,'JOB_PAUSE_SECONDS',0)
    original=maintenance.backup
    manager=maintenance.Maintenance(db)
    with patch('app.maintenance.backup',wraps=original) as copied:
        manager.trigger(action);await manager.task
    assert manager.last['status']=='success',manager.last
    assert manager.last['passes']>=4
    assert manager.last['deleted']['service_history']==14
    assert manager.last['completed_tables']==len(maintenance.CLEAN_TABLES)
    assert len(sql(db,'SELECT * FROM service_history'))==2
    assert sql(db,'SELECT * FROM service_history WHERE id=?',(pending,))
    assert copied.call_count==(1 if action=='maintenance' else 0)
    assert manager.progress()['result']['deleted']['service_history']==14
    assert manager.progress()['pass_number']==manager.last['passes']


@pytest.mark.asyncio
async def test_repeated_no_progress_stops_with_reason_not_infinite_loop(db,monkeypatch):
    history(db);history(db)
    monkeypatch.setattr(maintenance,'CLEAN_SECONDS',0)
    monkeypatch.setattr(maintenance,'JOB_PAUSE_SECONDS',0)
    manager=maintenance.Maintenance(db)
    with patch.object(manager,'_storage',side_effect=AssertionError('stalled jobs should not run expensive final statistics')):
        manager.trigger('force-maintenance');await manager.task
    assert manager.last['status']=='deferred'
    assert 'No progress' in manager.last['stop_reason']
    assert manager.last['passes']<=maintenance.STALLED_PASSES+2
    assert len(sql(db,'SELECT * FROM service_history'))==2


@pytest.mark.asyncio
async def test_newly_arriving_old_dated_rows_are_outside_this_job_snapshot(db,monkeypatch):
    for _ in range(7):history(db)
    monkeypatch.setattr(maintenance,'BATCH_SIZE',2);monkeypatch.setattr(maintenance,'BATCHES',1)
    monkeypatch.setattr(maintenance,'JOB_PAUSE_SECONDS',0)
    original=maintenance.clean;inserted=[]
    def arrivals(db,settings,job=None):
        result=original(db,settings,job)
        if not inserted:
            inserted.extend([history(db,identity='new-arrival'),history(db,identity='new-arrival')])
        return result
    manager=maintenance.Maintenance(db)
    with patch('app.maintenance.clean',side_effect=arrivals):
        manager.trigger('force-maintenance');await manager.task
    assert manager.last['status']=='success'
    assert len(sql(db,'SELECT * FROM service_history WHERE id IN (?,?)',inserted))==2
    assert manager.last['deleted']['service_history']==6
    # A later job captures those arrivals and removes the obsolete revision.
    manager.trigger('force-maintenance');await manager.task
    assert manager.last['status']=='success'
    assert not sql(db,'SELECT * FROM service_history WHERE id=?',(inserted[0],))


@pytest.mark.asyncio
async def test_shutdown_stops_between_passes_and_leaves_committed_progress(db,monkeypatch):
    for _ in range(10):history(db)
    monkeypatch.setattr(maintenance,'BATCH_SIZE',2);monkeypatch.setattr(maintenance,'BATCHES',1)
    manager=maintenance.Maintenance(db);original=maintenance.clean
    def stop_after_pass(db,settings,job=None):
        result=original(db,settings,job);manager.stopping.set();return result
    with patch('app.maintenance.clean',side_effect=stop_after_pass):
        manager.trigger('force-maintenance');await manager.task
    assert manager.last['status']=='deferred'
    assert 'shutting down' in manager.last['stop_reason']
    assert manager.last['deleted']['service_history']==2
    assert not db._conn.in_transaction


@pytest.mark.asyncio
async def test_failed_cursor_saves_do_not_repeatedly_rescan_protected_prefix(db,monkeypatch):
    for index in range(8):history(db,identity='protected-'+str(index))
    for _ in range(7):history(db,identity='tail')
    monkeypatch.setattr(maintenance,'BATCH_SIZE',2);monkeypatch.setattr(maintenance,'BATCHES',1)
    monkeypatch.setattr(maintenance,'JOB_PAUSE_SECONDS',0)
    original=db.set_setting
    def busy_cursor(key,value):
        if key=='maintenance_scan_cursors':
            import sqlite3
            raise sqlite3.OperationalError('database is locked')
        return original(key,value)
    monkeypatch.setattr(db,'set_setting',busy_cursor)
    manager=maintenance.Maintenance(db)
    manager.trigger('force-maintenance');await manager.task
    assert manager.last['status']=='deferred'
    assert manager.last['deleted']['service_history']==6
    assert manager.last['passes']<20
    assert len(sql(db,'SELECT * FROM service_history'))==9
