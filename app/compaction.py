"""Offline compaction controlled by a parent process outside the web server."""
from contextlib import contextmanager, closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import uuid
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import socket


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def paths(database):
    base=str(Path(database).resolve())
    return {key:Path(base+'.compaction-'+key+'.json') for key in ('request','status','closed')}


def read(path):
    try:
        value=json.loads(path.read_text())
        return value if isinstance(value,dict) else {}
    except (OSError,ValueError):
        return {}


def write(path, value):
    temporary=path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp')
    try:
        with temporary.open('x',encoding='utf-8') as stream:
            temporary.chmod(0o600)
            json.dump(value,stream)
            stream.flush();os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def available():
    try:
        pid=int(os.environ.get('NOTICE_ECHO_SUPERVISOR_PID','0'))
        if pid<=0 or not os.environ.get('NOTICE_ECHO_SUPERVISOR_TOKEN'):
            return False
        os.kill(pid,0)
        return True
    except (ValueError,OSError):
        return False


def status(database):
    return {'available':database!=':memory:' and available(), 'offline':False, 'server_pid':os.getpid(), 'job':read(paths(database)['status']) if database!=':memory:' else {}}


def job_progress(database,job=None):
    job=read(paths(database)['status']) if job is None else job
    try:elapsed=(datetime.now(timezone.utc)-datetime.fromisoformat(job['started'])).total_seconds()
    except (KeyError,ValueError):elapsed=0
    return dict(running=True,action='compact',status='running',elapsed_seconds=max(0,round(elapsed,1)),
                activity=job.get('activity',{'stage':job.get('status','compacting')}),updated_at=stamp())


def request(database, settings):
    if database==':memory:' or not available():
        raise RuntimeError('Page compaction requires starting NoticeEcho with python -m app.main')
    files=paths(database)
    value=dict(id=uuid.uuid4().hex,status='requested',started=stamp(),
               token=os.environ['NOTICE_ECHO_SUPERVISOR_TOKEN'],settings=settings)
    created=False
    try:
        with files['request'].open('x',encoding='utf-8') as stream:
            created=True
            files['request'].chmod(0o600)
            json.dump(value,stream)
    except FileExistsError:
        raise RuntimeError('Compaction is already requested') from None
    except BaseException:
        if created:files['request'].unlink(missing_ok=True)
        raise
    try:
        write(files['status'],{k:v for k,v in value.items() if k not in ('token','settings')})
    except BaseException:
        files['request'].unlink(missing_ok=True)
        raise
    return read(files['status'])


def offline(database, settings, progress=lambda stage:None, activity_callback=None):
    from .maintenance import backup, connection, storage, verify
    class OfflineDatabase(SimpleNamespace):
        def __setattr__(self,key,value):
            super().__setattr__(key,value)
            if key=='maintenance_activity' and activity_callback:activity_callback(value)
    db=OfflineDatabase(path=str(Path(database).resolve()),_lock=threading.Lock())
    progress('checking')
    verify(Path(db.path),True)
    progress('backup')
    snapshot=backup(db,settings['maintenance_backup_keep'],seconds=settings['maintenance_backup_seconds'],
                    days=settings['maintenance_backup_days'])
    # Publish the verified path even if a later space/locking check fails.
    with closing(sqlite3.connect(db.path)) as conn:
        conn.execute("INSERT INTO settings(key,value) VALUES('maintenance_last_backup',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(json.dumps(snapshot),))
        conn.commit()
    before=storage(db,detailed=False)
    if before['free_disk_bytes']<before['logical_bytes']*3+1024*1024:
        raise RuntimeError('Insufficient disk space for offline compaction; verified backup retained at '+snapshot['path'])
    progress('compacting')
    with connection(db) as conn:
        conn.execute('PRAGMA locking_mode=EXCLUSIVE')
        # Retain an exclusive SQLite lock across checkpoint and VACUUM. Refuse
        # active external database users rather than deleting WAL files.
        conn.execute('BEGIN EXCLUSIVE');conn.commit()
        checkpoint=conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        if checkpoint[0]:
            raise RuntimeError('Database still in use; offline compaction aborted')
        conn.execute('VACUUM')
    progress('verifying')
    check=verify(Path(db.path),True)
    after=storage(db,detailed=False)
    return dict(backup=snapshot,check=check,before_bytes=before['database_bytes'],after_bytes=after['database_bytes'],
                reclaimed_bytes=max(0,before['database_bytes']-after['database_bytes']))


@contextmanager
def progress_server(database,host,port,current=None):
    """Read-only progress/liveness while SQLite and the normal server are offline."""
    if port is None:
        yield;return
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_GET(self):
            job=current() if current else read(paths(database)['status'])
            if self.path=='/troubleshoot/compaction':
                value=dict(available=True,offline=True,server_pid=os.getpid(),job=job);code=200
            elif self.path=='/troubleshoot/database/progress':
                value=job_progress(database,job);code=200
            elif self.path=='/healthz':value={'status':'maintenance'};code=200
            else:value={'detail':'Offline database compaction; application access paused'};code=503
            payload=json.dumps(value).encode()
            self.send_response(code);self.send_header('Content-Type','application/json');self.send_header('Cache-Control','no-store')
            self.send_header('Content-Length',str(len(payload)));self.end_headers()
            try:self.wfile.write(payload)
            except (BrokenPipeError,ConnectionResetError):pass
        def do_POST(self):
            self.send_response(503);self.send_header('Content-Length','0');self.end_headers()
    class Server(ThreadingHTTPServer):
        allow_reuse_address=True
        daemon_threads=True
        address_family=socket.AF_INET6 if ':' in (host or '') else socket.AF_INET
    server=Server((host or '127.0.0.1',port),Handler)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:yield
    finally:server.shutdown();server.server_close();thread.join()


@contextmanager
def supervisor_lock(database):
    path=Path(str(Path(database).resolve())+'.supervisor.lock')
    path.parent.mkdir(parents=True,exist_ok=True)
    with path.open('a+b') as stream:
        if os.name=='nt':
            import msvcrt
            stream.seek(0);stream.write(b'0');stream.flush();stream.seek(0)
            msvcrt.locking(stream.fileno(),msvcrt.LK_NBLCK,1)
        else:
            import fcntl
            fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
        yield


def supervise(database, command=None, *, host=None,port=None):
    """Never compact until the child exits and confirms graceful quiescence."""
    files=paths(database);token=uuid.uuid4().hex;stopping=[False];child=None
    def stop(signum,frame):
        stopping[0]=True
        if child is not None and child.poll() is None:child.terminate()
    handlers={s:signal.signal(s,stop) for s in (signal.SIGTERM,signal.SIGINT)}
    try:
        with supervisor_lock(database):
            stale=read(files['status'])
            if stale.get('status') in ('requested','stopping','checking','backup','compacting','verifying'):
                write(files['status'],dict(stale,status='failed',error='Compaction interrupted; inspect the database and retained backup before retrying',finished=stamp()))
            files['request'].unlink(missing_ok=True)
            env=dict(os.environ,NOTICE_ECHO_SUPERVISOR_PID=str(os.getpid()),NOTICE_ECHO_SUPERVISOR_TOKEN=token)
            while not stopping[0]:
                files['closed'].unlink(missing_ok=True)
                child=subprocess.Popen(command or [sys.executable,'-m','app.main','--serve'],env=env)
                if stopping[0]:child.terminate()
                job=None
                while child.poll() is None and not stopping[0]:
                    value=read(files['request'])
                    if value.get('token')==token:
                        job=value
                        time.sleep(1)  # Let the accepted HTTP response reach the browser.
                        public={k:v for k,v in job.items() if k not in ('token','settings')}
                        write(files['status'],dict(public,status='stopping'))
                        # The child observes its accepted request and asks
                        # Uvicorn to shut down gracefully on every platform.
                        break
                    time.sleep(.2)
                code=child.wait()
                if stopping[0]:return 0
                if job is None:
                    value=read(files['request'])
                    if value.get('token')==token:job=value
                if job is None:return code if code>=0 else 128-code
                public={k:v for k,v in job.items() if k not in ('token','settings')}
                try:
                    closed=read(files['closed'])
                    if closed.get('token')!=token or not closed.get('ready'):
                        raise RuntimeError('Server did not confirm idle transmissions and closed database connections; compaction skipped')
                    state=dict(public);last_update=[0.0]
                    def phase(stage):
                        state.update(status=stage,activity={'stage':stage,'updated_at':stamp()})
                        write(files['status'],state);last_update[0]=time.monotonic()
                    def detail(value):
                        previous=state.get('activity',{}).get('stage')
                        state['activity']=value
                        if previous!=value.get('stage') or time.monotonic()-last_update[0]>=1 or value.get('remaining_pages')==0:
                            write(files['status'],state);last_update[0]=time.monotonic()
                    with progress_server(database,host,port,current=lambda:dict(state)):
                        result=offline(database,job['settings'],phase,activity_callback=detail)
                    write(files['status'],dict(public,status='success',finished=stamp(),**result))
                except Exception as exc:
                    write(files['status'],dict(public,status='failed',finished=stamp(),error=str(exc)))
                files['request'].unlink(missing_ok=True)
                # Restart after success or failure; no database file replacement.
    finally:
        if child is not None and child.poll() is None:
            child.terminate();child.wait()
        for sig,handler in handlers.items():signal.signal(sig,handler)
