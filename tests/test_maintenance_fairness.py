"""Retention must reach history despite slow earlier tables and expensive batches."""
from contextlib import contextmanager
import sqlite3

from app import maintenance
from test_maintenance import db, history, sql


def test_budget_exhaustion_resumes_with_other_tables_instead_of_starting_over(db,monkeypatch):
    old=history(db);keeper=history(db)
    with db.transaction('old absent catalogue') as conn:
        conn.execute("INSERT INTO source_catalogue(source,feed,item_id,payload,present,last_seen,missing_polls) VALUES('rfs','incidents','old','{}',0,'2000-01-01',2)")
    db.set_setting('maintenance_next_table','source_catalogue')
    clock=[0.0];original=maintenance.connection
    monkeypatch.setattr(maintenance.time,'monotonic',lambda:clock[0])
    @contextmanager
    def slow_catalogue(*args,**kwargs):
        with original(*args,**kwargs) as conn:yield conn
        if kwargs.get('operation')=='cleanup source_catalogue':clock[0]=11
    monkeypatch.setattr(maintenance,'connection',slow_catalogue)
    first=maintenance.clean(db,maintenance.DEFAULTS)
    assert first['source_catalogue']==1 and first['service_history']==0
    assert db.get_setting('maintenance_next_table')!='source_catalogue'
    clock[0]=0
    second=maintenance.clean(db,maintenance.DEFAULTS)
    assert second['service_history']==1
    assert [r['id'] for r in sql(db,'SELECT id FROM service_history')]==[keeper]


def test_interrupted_history_batch_retries_smaller_without_losing_protection(db,monkeypatch):
    obsolete=[history(db) for _ in range(6)];keeper=history(db)
    pending=history(db,identity='pending',status='failed')
    attempts=[];original=maintenance.connection
    class Limited:
        def __init__(self,conn):self.conn=conn
        def execute(self,query,args=()):
            if query.startswith('DELETE FROM service_history'):
                size=query.split('AND (',1)[0].count('?')
                attempts.append(size)
                if size>2:
                    exc=sqlite3.OperationalError('interrupted');exc.sqlite_errorcode=sqlite3.SQLITE_INTERRUPT
                    raise exc
            return self.conn.execute(query,args)
    @contextmanager
    def limited(*args,**kwargs):
        with original(*args,**kwargs) as conn:
            yield Limited(conn) if kwargs.get('operation')=='cleanup service_history' else conn
    monkeypatch.setattr(maintenance,'connection',limited)
    monkeypatch.setattr(maintenance,'QUERY_SECONDS',0.000001)
    # Keep the tiny execution allowance out of actual SQLite; the wrapper
    # injects deterministic interrupts only for oversized history batches.
    @contextmanager
    def deterministic(*args,**kwargs):
        kwargs['budget']=None
        with limited(*args,**kwargs) as conn:yield conn
    monkeypatch.setattr(maintenance,'connection',deterministic)
    result=maintenance.clean(db,maintenance.DEFAULTS)
    assert result['service_history']==6 and max(attempts)>2 and min(attempts)<=2
    assert {r['id'] for r in sql(db,'SELECT id FROM service_history')}=={keeper,pending}
    assert not db._conn.in_transaction
    assert maintenance.clean(db,maintenance.DEFAULTS)['service_history']==0


def test_metadata_reduction_retries_smaller_and_counts_only_committed_changes(db,monkeypatch):
    from test_database_storage_recovery import evidence,insert_legacy
    for _ in range(3):insert_legacy(db,evidence())
    before=sum(len(r['metadata'].encode()) for r in sql(db,'SELECT metadata FROM service_history'))
    original=maintenance.connection;compact=maintenance.history_metadata.compact;size=[50]
    class Limited:
        def __init__(self,conn):self.conn=conn
        def execute(self,query,args=()):
            if query.startswith('SELECT id,metadata'):size[0]=args[-1]
            return self.conn.execute(query,args)
    @contextmanager
    def limited(*args,**kwargs):
        kwargs['budget']=None
        with original(*args,**kwargs) as conn:yield Limited(conn)
    def interrupt(conn,value):
        result=compact(conn,value)
        if size[0]>1:
            exc=sqlite3.OperationalError('interrupted');exc.sqlite_errorcode=sqlite3.SQLITE_INTERRUPT
            raise exc
        return result
    monkeypatch.setattr(maintenance,'connection',limited)
    monkeypatch.setattr(maintenance.history_metadata,'compact',interrupt)
    result=maintenance.normalise_history(db)
    after=sum(len(r['metadata'].encode()) for r in sql(db,'SELECT metadata FROM service_history'))
    assert result['changed']==3 and result['saved_bytes']==before-after
    assert result['batch_size']==1 and not result['deferred']
    assert len(sql(db,'SELECT * FROM notice_catalogue_snapshots'))==1
    assert not db._conn.in_transaction


def test_log_turn_is_revisited_when_a_later_history_turn_releases_it(db):
    obsolete=history(db)
    attempt=db.begin_transmission(0,'Old text','meshcore',False,context=(obsolete,0,1))
    keeper=history(db)
    with db.transaction('old completed log') as conn:
        conn.execute("UPDATE transmit_log SET ts='2000-01-01',outcome='rejected',evidence='{}' WHERE id=?",(attempt,))
    db.set_setting('maintenance_next_table','transmit_log')
    result=maintenance.clean(db,maintenance.DEFAULTS)
    assert result['service_history']==1 and result['transmit_log']==1
    assert [r['id'] for r in sql(db,'SELECT id FROM service_history')]==[keeper]


def test_shorter_saved_retention_revisits_earlier_ids(db):
    history(db);keeper=history(db)
    keys=('maintenance_history_days','maintenance_log_days','maintenance_event_days','maintenance_error_days','maintenance_stale_days')
    db.set_setting('maintenance_retention_policy',{key:maintenance.DEFAULTS[key] for key in keys})
    db.set_setting('maintenance_scan_cursors',{'service_history':1000000})
    result=maintenance.clean(db,maintenance.DEFAULTS|{'maintenance_history_days':30})
    assert result['service_history']==1
    assert [r['id'] for r in sql(db,'SELECT id FROM service_history')]==[keeper]
