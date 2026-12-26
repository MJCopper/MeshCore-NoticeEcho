"""Backup expiry, slow storage, shared historical evidence and cheap status refreshes."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
from unittest.mock import patch

import httpx
import pytest

from app.db import Database
from app import maintenance
from app.history_metadata import expand
from app.notice_selection import evaluate
from test_maintenance import db, history, sql
from test_troubleshooting import environment


def evidence(source='bom'):
    return {'notice_selection':evaluate(source,{'type':'Severe Thunderstorm Warning','level':'Advice'},{}).metadata(),
            'unchanged_evidence':{'text':'retain exactly','parts':[1,2]}}


def insert_legacy(db, metadata, **kwargs):
    identity=db.add_service_history('bom','legacy','Warning',metadata={},**kwargs)
    with db.transaction('legacy fixture') as conn:
        conn.execute('UPDATE service_history SET metadata=? WHERE id=?',(json.dumps(metadata),identity))
    return identity


def test_new_history_shares_full_catalogue_and_preserves_public_evidence(db):
    original=evidence()
    ids=[db.add_service_history('bom',str(i),'Warning',metadata=original) for i in range(3)]
    assert len(sql(db,'SELECT * FROM notice_catalogue_snapshots'))==1
    compact=json.loads(db.latest_history('2')['metadata'])
    assert len(json.dumps(compact))<len(json.dumps(original))/2
    assert compact['notice_selection']['catalogue']['version']==original['notice_selection']['catalogue']['version']
    assert compact['notice_selection']['dimensions']==original['notice_selection']['dimensions']
    assert db.query_service_history()[0]['metadata']==original
    assert 'dimensions' in original['notice_selection']['catalogue']  # No caller mutation.
    assert [r['id'] for r in db.query_service_history()]==ids[::-1]


def test_catalogue_versions_and_sources_remain_distinct_and_atomic(db):
    first=evidence();second=evidence();second['notice_selection']['catalogue']['version']=999
    for value in (first,second,evidence('rfs')):db.add_service_history('bom','id','Warning',metadata=value)
    assert len(sql(db,'SELECT * FROM notice_catalogue_snapshots'))==3
    before=len(db.query_service_history())
    with pytest.raises(TypeError):db.add_service_history('bom','broken','Warning',metadata=first|{'bad':object()})
    assert len(db.query_service_history())==before and not db._conn.in_transaction


def test_lossless_batched_history_conversion_preserves_delivery_and_restarts(tmp_path,monkeypatch):
    db=Database(str(tmp_path/'restart.db'))
    original=evidence();identities=[insert_legacy(db,original,transmit_status='failed',transmitted_text='Recorded radio text') for _ in range(5)]
    before=[dict(r) for r in sql(db,'SELECT * FROM service_history')]
    monkeypatch.setattr(maintenance,'BATCH_SIZE',2)
    result=maintenance.normalise_history(db)
    assert result['changed']==5 and result['saved_bytes']>0 and not result['deferred']
    for row,expected in zip(sql(db,'SELECT * FROM service_history'),before):
        actual=dict(row);metadata=json.loads(actual.pop('metadata'));expected.pop('metadata')
        assert actual==expected
        assert expand(db._conn,metadata)==original
    assert maintenance.normalise_history(db)['changed']==0
    assert len(sql(db,'SELECT * FROM notice_catalogue_snapshots'))==1
    db.close();reopened=Database(db.path)
    try:
        assert maintenance.normalise_history(reopened)['changed']==0
        assert all(row['metadata']==original for row in reopened.query_service_history())
        assert [r['id'] for r in reopened.query_service_history()]==identities[::-1]
    finally:reopened.close()


def test_conversion_rolls_back_snapshot_and_cursor_on_failure(db):
    insert_legacy(db,evidence())
    with patch('app.history_metadata.compact',side_effect=RuntimeError('stop conversion')):
        with pytest.raises(RuntimeError):maintenance.normalise_history(db)
    assert not db._conn.in_transaction and db.get_setting('maintenance_metadata_cursor',0)==0
    assert not sql(db,'SELECT * FROM notice_catalogue_snapshots')
    assert maintenance.normalise_history(db)['changed']==1


def test_conversion_budget_commits_a_batch_and_resumes_at_saved_cursor(db,monkeypatch):
    for _ in range(5):insert_legacy(db,evidence())
    clock=[0.0]
    monkeypatch.setattr(maintenance,'BATCH_SIZE',2)
    monkeypatch.setattr(maintenance.time,'monotonic',lambda:clock[0])
    monkeypatch.setattr(maintenance.time,'sleep',lambda _:clock.__setitem__(0,6.0))
    first=maintenance.normalise_history(db)
    assert first['deferred'] and first['changed']==2 and first['cursor']==2
    assert db.get_setting('maintenance_metadata_cursor')==2
    clock[0]=0
    second=maintenance.normalise_history(db)
    assert second['changed']==2 and second['cursor']==4 and second['deferred']
    clock[0]=0
    third=maintenance.normalise_history(db)
    assert third['changed']==1 and not third['deferred']
    assert all(row['metadata']==evidence() for row in db.query_service_history())


@pytest.mark.asyncio
async def test_failed_backup_never_converts_or_purges_history(db):
    insert_legacy(db,evidence());before=[tuple(r) for r in sql(db,'SELECT * FROM service_history')]
    manager=maintenance.Maintenance(db)
    with patch('app.maintenance.backup',side_effect=TimeoutError('slow backup')):
        manager.trigger('maintenance');await manager.task
    assert manager.last['status']=='failed'
    assert [tuple(r) for r in sql(db,'SELECT * FROM service_history')]==before
    assert not sql(db,'SELECT * FROM notice_catalogue_snapshots')


def test_backup_contains_shared_definitions_and_old_records_before_conversion(db):
    original=evidence();insert_legacy(db,original)
    snapshot=maintenance.backup(db,7)
    maintenance.normalise_history(db)
    with sqlite3.connect(snapshot['path']) as conn:
        assert json.loads(conn.execute('SELECT metadata FROM service_history').fetchone()[0])==original
    second=maintenance.backup(db,7)
    with sqlite3.connect(second['path']) as conn:
        assert expand(conn,json.loads(conn.execute('SELECT metadata FROM service_history').fetchone()[0]))==original


def test_backup_age_uses_creation_date_and_retains_last_good_on_failure(db):
    first=maintenance.backup(db,100)
    path=Path(first['path']);old=path.with_name('noticeecho-20200101T000000Z-old.db');path.rename(old)
    os.utime(old,None)  # Copying a snapshot must not defeat the age limit.
    orphan=old.with_name('noticeecho-20200101T000000Z-orphan.partial-shm');orphan.write_bytes(b'old')
    with patch('app.maintenance.verify',side_effect=RuntimeError('verification failed')):
        with pytest.raises(RuntimeError):maintenance.backup(db,100,days=30)
    assert old.exists() and not orphan.exists()
    good=maintenance.backup(db,100,days=30)
    assert not old.exists() and not orphan.exists() and Path(good['path']).exists()


def test_age_and_count_limits_are_both_applied(db):
    directory=Path(db.path+'.backups');directory.mkdir()
    now=datetime.now(timezone.utc)
    paths=[]
    for age in (2,20,31):
        date=(now-timedelta(days=age)).strftime('%Y%m%dT%H%M%SZ')
        path=directory/f'noticeecho-{date}-old.db';path.write_bytes(b'old verified placeholder');paths.append(path)
    maintenance.backup(db,100,days=30)
    assert paths[0].exists() and paths[1].exists() and not paths[2].exists()
    maintenance.backup(db,1,days=30)
    assert len(list(directory.glob('*.db')))==1


def test_excess_backups_are_removed_before_space_preflight(db):
    import shutil
    good=Path(maintenance.backup(db,100)['path']);directory=good.parent
    paths=[]
    for age in range(1,31):
        date=(datetime.now(timezone.utc)-timedelta(days=age)).strftime('%Y%m%dT%H%M%SZ')
        path=directory/f'noticeecho-{date}-fixture.db';shutil.copyfile(good,path);paths.append(path)
    good.unlink()
    def preflight(*args,**kwargs):
        assert set(directory.glob('*.db'))==set(paths[:7])
        return dict(logical_bytes=1000,wal_bytes=0,free_disk_bytes=0)
    with patch('app.maintenance.storage',side_effect=preflight):
        with pytest.raises(RuntimeError,match='Insufficient disk'):maintenance.backup(db,7)
    assert len(list(directory.glob('*.db')))==7


def test_upfront_pruning_protects_recorded_verified_backup_outside_newest_set(db):
    import shutil
    good=Path(maintenance.backup(db,100)['path']);directory=good.parent
    old=directory/'noticeecho-20200101T000000Z-verified.db';good.rename(old)
    db.set_setting('maintenance_last_backup',{'path':str(old),'status':'verified'})
    for i in range(10):shutil.copyfile(old,directory/f'noticeecho-20261226T0000{i:02d}Z-new.db')
    with patch('app.maintenance.storage',return_value=dict(logical_bytes=1000,wal_bytes=0,free_disk_bytes=0)):
        with pytest.raises(RuntimeError,match='Insufficient disk'):maintenance.backup(db,7)
    assert old.exists() and len(list(directory.glob('*.db')))==7


def test_configured_backup_budget_allows_copy_longer_than_sixty_seconds(db,monkeypatch):
    clock=[0.0];original=maintenance.connection
    class Slow:
        def __init__(self,conn):self.conn=conn
        def __getattr__(self,key):return getattr(self.conn,key)
        def backup(self,*args,**kwargs):
            clock[0]+=61
            return self.conn.backup(*args,**kwargs)
    @contextmanager
    def slow_connection(*args,**kwargs):
        with original(*args,**kwargs) as conn:yield Slow(conn)
    monkeypatch.setattr(maintenance,'connection',slow_connection)
    monkeypatch.setattr(maintenance.time,'monotonic',lambda:clock[0])
    assert maintenance.backup(db,7,seconds=600)['status']=='verified'
    with pytest.raises(TimeoutError,match='60-second'):maintenance.backup(db,7,seconds=60)
    assert not list(Path(db.path+'.backups').glob('*.partial*'))


def test_backup_preflight_does_not_count_history(db):
    with patch('app.maintenance.storage',wraps=maintenance.storage) as measured:
        maintenance.backup(db,7)
    assert measured.call_args.kwargs=={'detailed':False}


def test_reported_disk_space_can_fit_snapshot_and_reserve(db):
    from types import SimpleNamespace
    info=maintenance.storage(db,detailed=False)
    info.update(logical_bytes=862343168,free_disk_bytes=1639718912,wal_bytes=71716872)
    with patch('app.maintenance.storage',return_value=info), patch('app.maintenance.shutil.disk_usage',return_value=SimpleNamespace(free=1639718912)):
        assert maintenance.backup(db,7)['status']=='verified'


def test_preflight_preserves_wal_reserve_and_reports_required_space(db):
    good=maintenance.backup(db,7)
    info=maintenance.storage(db,detailed=False)
    info.update(logical_bytes=862343168,wal_bytes=400000000,free_disk_bytes=1262343167)
    with patch('app.maintenance.storage',return_value=info):
        with pytest.raises(RuntimeError,match='need 1262343168 bytes'):maintenance.backup(db,7)
    assert Path(good['path']).exists()


def test_disk_space_drop_during_copy_cleans_partial_and_keeps_last_good(db):
    from types import SimpleNamespace
    good=maintenance.backup(db,1)
    info=maintenance.storage(db,detailed=False)
    info['free_disk_bytes']=10**10
    with patch('app.maintenance.storage',return_value=info), patch('app.maintenance.shutil.disk_usage',return_value=SimpleNamespace(free=1)):
        with pytest.raises(RuntimeError,match='preserve disk space'):maintenance.backup(db,1)
    assert Path(good['path']).exists()
    assert not list(Path(db.path+'.backups').glob('*.partial*'))


def test_status_cache_serializes_concurrent_scans_and_refreshes_after_work(db):
    manager=maintenance.Maintenance(db)
    with patch('app.maintenance.storage',wraps=maintenance.storage) as measured:
        with ThreadPoolExecutor(max_workers=4) as pool:results=list(pool.map(lambda _:manager._storage(),range(4)))
        assert measured.call_count==1 and all(row==results[0] for row in results)
        manager._storage_cache=(0,manager._storage_cache[1]);manager._storage()
        assert measured.call_count==2
        manager._work('check')
        assert measured.call_count==3


@pytest.mark.asyncio
async def test_backup_age_and_budget_settings_round_trip_and_reject_invalid(environment):
    app=environment
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        for key,value in [('maintenance_backup_days',0),('maintenance_backup_seconds',59),('maintenance_backup_seconds',3601)]:
            assert (await client.post('/troubleshoot/database/settings',json={key:value})).status_code==422
        response=await client.post('/troubleshoot/database/settings',json={'maintenance_backup_days':30,'maintenance_backup_seconds':900})
        assert response.status_code==200
        assert app.state.db.get_setting('maintenance_backup_days')==30
        assert app.state.db.get_setting('maintenance_backup_seconds')==900
        assert not app.state.tx.sent
