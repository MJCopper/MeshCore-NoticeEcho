"""Offline compaction and supervised HTTP restart, with isolated databases/radios disabled."""
import json
import os
from pathlib import Path
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from unittest.mock import patch

import httpx
import pytest

from app import compaction
from app.db import Database
from app.maintenance import DEFAULTS
from test_maintenance import db
from test_troubleshooting import environment


def seed(path):
    database=Database(str(path))
    for key in ('bom_enabled','rfs_enabled','traffic_enabled','meshcore_enabled','maintenance_enabled'):
        database.set_setting(key,False)
    database.add_service_history('bom','proof','Preserved notice',transmit_status='accepted',transmitted_text='Exact radio text')
    with database.transaction('unused pages') as conn:
        conn.execute('CREATE TABLE compaction_proof (id INTEGER PRIMARY KEY, content BLOB)')
        conn.execute('INSERT INTO compaction_proof VALUES (1,zeroblob(1048576))')
        conn.execute('INSERT INTO compaction_proof VALUES (2,zeroblob(1048576))')
        conn.execute('DELETE FROM compaction_proof WHERE id=2')
    database.close()


def test_offline_compaction_preserves_rows_and_produces_verified_backup(tmp_path):
    path=tmp_path/'noticeecho.db';seed(path);stages=[]
    result=compaction.offline(path,DEFAULTS,stages.append)
    assert stages==['checking','backup','compacting','verifying']
    assert result['check']['result']=='ok' and result['after_bytes']<result['before_bytes']
    assert Path(result['backup']['path']).is_file()
    for target in (path,Path(result['backup']['path'])):
        with sqlite3.connect(target) as conn:
            assert conn.execute('SELECT transmitted_text FROM service_history').fetchone()[0]=='Exact radio text'
            assert conn.execute('SELECT length(content) FROM compaction_proof').fetchone()[0]==1048576


def test_low_disk_or_failed_backup_never_runs_vacuum(tmp_path):
    path=tmp_path/'noticeecho.db';seed(path)
    with patch('app.maintenance.backup',side_effect=RuntimeError('backup failed')):
        stages=[]
        with pytest.raises(RuntimeError,match='backup failed'):compaction.offline(path,DEFAULTS,stages.append)
        assert 'compacting' not in stages
    with patch('app.maintenance.storage',return_value={'free_disk_bytes':0,'logical_bytes':1000}):
        with patch('app.maintenance.backup',return_value={'path':'verified.db'}):
            with pytest.raises(RuntimeError,match='Insufficient disk'):compaction.offline(path,DEFAULTS)
    with sqlite3.connect(path) as conn:assert conn.execute('PRAGMA freelist_count').fetchone()[0]>0


def test_external_writer_prevents_compaction(tmp_path):
    path=tmp_path/'noticeecho.db';seed(path)
    with sqlite3.connect(path) as external:
        external.execute('BEGIN IMMEDIATE')
        with patch('app.maintenance.backup',return_value={'path':'verified.db'}):
            with pytest.raises(sqlite3.OperationalError):compaction.offline(path,DEFAULTS)
        external.rollback()
    with sqlite3.connect(path) as conn:assert conn.execute('PRAGMA quick_check').fetchone()[0]=='ok'


@pytest.mark.asyncio
async def test_api_confirmation_busy_and_unsupported_startup(environment):
    app=environment
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        assert (await client.post('/troubleshoot/database/action',json={'action':'compact'})).status_code==422
        response=await client.post('/troubleshoot/database/action',json={'action':'compact','confirm_compact':True})
        assert response.status_code==409
        app.state.maintenance.running=True
        assert (await client.post('/troubleshoot/database/action',json={'action':'compact','confirm_compact':True})).status_code==409
        app.state.maintenance.running=False
        with patch('app.compaction.request',return_value={'status':'requested','id':'test'}):
            assert (await client.post('/troubleshoot/database/action',json={'action':'compact','confirm_compact':True})).status_code==200
        assert app.state.compaction_pending and app.state.maintenance.running
        assert (await client.post('/troubleshoot/database/action',json={'action':'check'})).status_code==409
        assert not app.state.tx.sent


@pytest.mark.asyncio
async def test_pending_compaction_blocks_normal_requests_but_keeps_status():
    from app.main import create_app
    from types import SimpleNamespace
    app=create_app();app.state.compaction_pending=True;app.state.db=SimpleNamespace(path=':memory:')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        assert (await client.get('/')).status_code==503
        assert (await client.get('/readyz')).status_code==503
        assert (await client.get('/healthz')).status_code==200
        assert (await client.get('/troubleshoot/compaction')).status_code==200


def test_atomic_request_and_duplicate_refusal(tmp_path,monkeypatch):
    path=tmp_path/'noticeecho.db';seed(path)
    monkeypatch.setenv('NOTICE_ECHO_SUPERVISOR_PID',str(os.getpid()))
    monkeypatch.setenv('NOTICE_ECHO_SUPERVISOR_TOKEN','test')
    job=compaction.request(path,DEFAULTS)
    assert 'token' not in job and 'settings' not in job
    with pytest.raises(RuntimeError,match='already requested'):compaction.request(path,DEFAULTS)


def test_invalid_control_status_cannot_prevent_service_startup(tmp_path):
    path=tmp_path/'status.json'
    for value in ('broken json','null','[]','42'):
        path.write_text(value)
        assert compaction.read(path)=={}


def test_request_publication_failure_does_not_leave_a_shutdown_request(tmp_path,monkeypatch):
    path=tmp_path/'noticeecho.db';seed(path)
    monkeypatch.setattr(compaction,'available',lambda:True)
    monkeypatch.setenv('NOTICE_ECHO_SUPERVISOR_TOKEN','test')
    with patch('app.compaction.write',side_effect=OSError('disk full')):
        with pytest.raises(OSError):compaction.request(path,DEFAULTS)
    assert not compaction.paths(path)['request'].exists()
    with patch('app.compaction.json.dump',side_effect=OSError('disk full')):
        with pytest.raises(OSError):compaction.request(path,DEFAULTS)
    assert not compaction.paths(path)['request'].exists()


@pytest.mark.parametrize('ready',[False,None])
def test_supervisor_refuses_missing_or_failed_shutdown_ack_and_restarts(tmp_path,monkeypatch,ready):
    path=tmp_path/'noticeecho.db';seed(path);files=compaction.paths(path);children=[]
    class Child:
        def __init__(self,command,env):
            self.index=len(children);self.waited=False;children.append(self)
            if self.index==0:
                compaction.write(files['request'],dict(token=env['NOTICE_ECHO_SUPERVISOR_TOKEN'],id='test',settings=DEFAULTS))
                if ready is not None:compaction.write(files['closed'],dict(token=env['NOTICE_ECHO_SUPERVISOR_TOKEN'],ready=ready))
        def poll(self):return 0 if self.index or self.waited else None
        def wait(self):self.waited=True;return 0
        def terminate(self):self.waited=True
    monkeypatch.setattr(compaction.subprocess,'Popen',Child)
    monkeypatch.setattr(compaction.time,'sleep',lambda _:None)
    with patch('app.compaction.offline',side_effect=AssertionError('must not compact')):
        assert compaction.supervise(path)==0
    assert len(children)==2
    assert compaction.read(files['status'])['status']=='failed'
    assert not files['request'].exists()


@pytest.mark.parametrize('unhealthy',[False,True])
def test_real_supervisor_stops_compacts_and_restarts_server(tmp_path,unhealthy):
    path=tmp_path/'noticeecho.db';seed(path)
    if unhealthy:
        with sqlite3.connect(path) as conn:
            conn.execute('CREATE TABLE invalid_reference (ref INTEGER REFERENCES compaction_proof(id))')
            conn.execute('INSERT INTO invalid_reference VALUES (999)')
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
    env=dict(os.environ,NOTICE_ECHO_DB=str(path),NOTICE_ECHO_HOST='127.0.0.1',NOTICE_ECHO_PORT=str(port),
             PYTHONPATH=os.pathsep.join(str(Path(p or '.').resolve()) for p in sys.path))
    log=(tmp_path/'server.log').open('w')
    process=subprocess.Popen([sys.executable,'-m','app.main'],env=env,stdout=log,stderr=subprocess.STDOUT)
    base=f'http://127.0.0.1:{port}'
    try:
        def wait_for(predicate,seconds=40):
            deadline=time.monotonic()+seconds
            while time.monotonic()<deadline:
                try:
                    response=httpx.get(base+'/troubleshoot/compaction',timeout=1)
                    if response.status_code==200 and predicate(response.json()):return response.json()
                except httpx.HTTPError:pass
                if process.poll() is not None:break
                time.sleep(.1)
            pytest.fail('Server did not reach expected compaction state: '+(tmp_path/'server.log').read_text()[-4000:])
        before=wait_for(lambda value:value['available'])
        response=httpx.post(base+'/troubleshoot/database/action',json={'action':'compact','confirm_compact':True},timeout=5)
        assert response.status_code==200,response.text
        after=wait_for(lambda value:value['job'].get('status') in ('success','failed') and value['server_pid']!=before['server_pid'])
        job=after['job'];assert job['status']==('failed' if unhealthy else 'success'),job
        if not unhealthy:
            assert job['reclaimed_bytes']>0 and Path(job['backup']['path']).exists()
        with sqlite3.connect(path) as conn:
            assert conn.execute('SELECT transmitted_text FROM service_history').fetchone()[0]=='Exact radio text'
    finally:
        process.terminate()
        try:process.wait(timeout=20)
        except subprocess.TimeoutExpired:process.kill();process.wait()
        log.close()
