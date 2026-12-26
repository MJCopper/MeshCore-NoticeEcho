"""Live progress is database-independent and remains readable during offline compaction."""
import asyncio
from datetime import datetime,timedelta,timezone
import socket
import threading
from unittest.mock import patch

import httpx
import pytest

from app import compaction,maintenance
from test_maintenance import db,history
from test_troubleshooting import environment


@pytest.mark.asyncio
async def test_live_endpoint_never_reads_settings_or_database_counts(environment):
    app=environment;manager=maintenance.Maintenance(app.state.db);app.state.maintenance=manager
    manager.running=True;manager.last={'action':'force-maintenance','status':'running','started':datetime.now(timezone.utc).isoformat()}
    maintenance.activity(app.state.db,'cleanup',table='service_history',scanned={'service_history':50},deleted={'service_history':12})
    with patch.object(app.state.db,'all_settings',side_effect=AssertionError('must not query SQLite')),patch.object(app.state.db,'get_setting',side_effect=AssertionError('must not query settings')),patch('app.maintenance.storage',side_effect=AssertionError('must not recount')):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            result=await client.get('/troubleshoot/database/progress')
    assert result.status_code==200 and result.headers['cache-control']=='no-store'
    assert result.json()['activity']['deleted']['service_history']==12
    assert result.json()['running']


def test_progress_retains_committed_totals_across_stages_and_stops_elapsed_clock(db):
    manager=maintenance.Maintenance(db)
    for _ in range(3):history(db)
    maintenance.clean(db,maintenance.DEFAULTS)
    maintenance.activity(db,'quick integrity check')
    manager.last={'action':'force-maintenance','status':'success','started':'2026-01-01T00:00:00+00:00','finished':'2026-01-01T00:00:12+00:00'}
    progress=manager.progress()
    assert progress['elapsed_seconds']==12
    assert progress['result']['deleted']['service_history']==2
    assert progress['result']['cleanup']['scanned']['service_history']==3


def test_offline_readonly_progress_server_never_opens_database(tmp_path):
    path=tmp_path/'noticeecho.db';files=compaction.paths(path)
    compaction.write(files['status'],{'status':'compacting','started':datetime.now(timezone.utc).isoformat(),'activity':{'stage':'compacting'}})
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
    job=compaction.read(files['status'])
    with patch('app.compaction.sqlite3.connect',side_effect=AssertionError('must remain offline')),patch('app.compaction.read',side_effect=AssertionError('must use memory snapshot')):
        with compaction.progress_server(path,'127.0.0.1',port,current=lambda:dict(job)):
            base=f'http://127.0.0.1:{port}'
            progress=httpx.get(base+'/troubleshoot/database/progress').json()
            assert progress['running'] and progress['activity']['stage']=='compacting'
            assert httpx.get(base+'/troubleshoot/compaction').json()['job']['status']=='compacting'
            assert httpx.get(base+'/healthz').status_code==200
            assert httpx.get(base+'/readyz').status_code==503
            assert httpx.get(base+'/').status_code==503
            assert httpx.post(base+'/troubleshoot/database/action',json={'action':'force-maintenance'}).status_code==503


@pytest.mark.asyncio
async def test_slow_health_check_exposes_current_stage_without_waiting_for_result(db):
    manager=maintenance.Maintenance(db);entered=threading.Event();release=threading.Event()
    original=maintenance.verify
    def slow(*args,**kwargs):
        entered.set();release.wait(5);return original(*args,**kwargs)
    try:
        with patch('app.maintenance.verify',side_effect=slow):
            manager.trigger('check')
            for _ in range(100):
                if entered.is_set():break
                await asyncio.sleep(.01)
            assert entered.is_set()
            progress=manager.progress()
            assert progress['running'] and progress['activity']['stage']=='quick integrity check'
            release.set();await manager.task
    finally:release.set()
    assert not manager.progress()['running']


def test_backup_percent_is_actual_copy_pages(db):
    values=[]
    class Observed:
        path=db.path
        _lock=db._lock
        def __setattr__(self,key,value):
            if key=='maintenance_activity':values.append(value)
            object.__setattr__(self,key,value)
    assert maintenance.backup(Observed(),7)['status']=='verified'
    copies=[value for value in values if value['stage']=='backup']
    assert copies and copies[-1]['percent']==100
    assert copies[-1]['copied_pages']==copies[-1]['total_pages']
