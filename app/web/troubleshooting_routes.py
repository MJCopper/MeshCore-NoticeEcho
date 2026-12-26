"""Troubleshooting API; actions remain governed by saved broadcast settings."""
from __future__ import annotations

import asyncio
import json
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse, Response, JSONResponse
from pydantic import BaseModel

from ..diagnostic_logs import redact
from ..troubleshooting import SOURCES, diagnostics, utc

router = APIRouter(prefix='/troubleshoot')


class ReplayRequest(BaseModel):
    source: Literal['all','bom','rfs','traffic'] = 'all'
    mode: Literal['reprocess','resend'] = 'reprocess'


class StartRequest(BaseModel):
    token: str


def manager(request):
    return request.app.state.troubleshooting


@router.get('/status')
async def status(request: Request):
    return diagnostics(request.app)


@router.post('/radio/statistics')
async def local_statistics(request: Request):
    try:
        return await request.app.state.tx.check_local_statistics()
    except RuntimeError as exc:
        raise HTTPException(409 if 'busy' in str(exc).lower() else 503, str(exc))


@router.post('/preview')
async def preview(request: Request, body: ReplayRequest):
    try:
        return await manager(request).preview(body.source,body.mode)
    except RuntimeError as exc:
        raise HTTPException(409,str(exc))
    except ValueError as exc:
        raise HTTPException(400,str(exc))


@router.post('/replay')
async def replay(request: Request, body: StartRequest):
    try:
        return manager(request).start(body.token)
    except RuntimeError as exc:
        raise HTTPException(409,str(exc))
    except ValueError as exc:
        raise HTTPException(409,str(exc))


@router.get('/job')
async def job(request: Request):
    return manager(request).job or {'status':'idle'}


@router.post('/cancel')
async def cancel(request: Request):
    service=manager(request)
    if service.job and service.task and not service.task.done():
        service.job['cancel_requested']=True
        service.save()
    return service.job or {'status':'idle'}


@router.post('/poll/{source}')
async def poll_now(request: Request, source: Literal['all','bom','rfs','traffic']):
    service=manager(request)
    if service.lock.locked() or service.task and not service.task.done():
        raise HTTPException(409,'Another troubleshooting operation is running')
    selected=SOURCES if source=='all' else (source,)
    service.job=dict(id=utc(),mode='poll',source=source,status='running',started=utc(),finished='',
                     cancel_requested=False,processed=0,total=len(selected),results={},error='')
    service.save()
    async def run():
        try:
            async with service.lock:
                for name in selected:
                    if service.job['cancel_requested']:
                        break
                    p=getattr(request.app.state,'poller' if name=='bom' else name+'_poller')
                    await p.poll_once()
                    service.job['processed']+=1
                    service.job['results'][name]=p.status.last_poll_result if name=='bom' else p.last_result
                    service.save()
            service.job['status']='cancelled' if service.job['cancel_requested'] else 'completed'
        except asyncio.CancelledError:
            service.job['status']='interrupted'
        except Exception as exc:
            service.job.update(status='failed',error=str(exc))
        finally:
            service.job['finished']=utc()
            service.save()
    service.task=asyncio.create_task(run())
    return service.job


@router.get('/logs')
async def logs(request: Request, after: int = Query(0,ge=0), service: str = '', level: str = '', search: str = ''):
    return request.app.state.process_logs.query(after,service,level,search)


@router.get('/logs/download', response_class=PlainTextResponse)
async def download_logs(request: Request, service: str = '', level: str = '', search: str = ''):
    data=request.app.state.process_logs.query(0,service,level,search)
    return PlainTextResponse('\n'.join(json.dumps(row) for row in data['rows']),
                             headers={'Content-Disposition':'attachment; filename="noticeecho-logs.jsonl"'})


@router.get('/bundle')
async def bundle(request: Request):
    data=dict(generated=utc(),diagnostics=diagnostics(request.app),
              settings=redact(request.app.state.db.all_settings()),
              logs=request.app.state.process_logs.query(),job=manager(request).job)
    return Response(json.dumps(redact(data),indent=2),media_type='application/json',
                    headers={'Content-Disposition':'attachment; filename="noticeecho-diagnostics.json"'})


class DatabaseAction(BaseModel):
    action: Literal['maintenance','force-maintenance','backup','check','deep-check','compact'] = 'maintenance'
    confirm_purge: bool = False
    confirm_compact: bool = False


class MaintenanceSettings(BaseModel):
    maintenance_enabled: bool = True
    maintenance_history_days: int = 90
    maintenance_log_days: int = 90
    maintenance_event_days: int = 30
    maintenance_error_days: int = 30
    maintenance_stale_days: int = 30
    maintenance_backup_keep: int = 7
    maintenance_backup_days: int = 30
    maintenance_backup_seconds: int = 600

    model_config = {"extra": "forbid"}


def database_manager(request):
    from ..maintenance import Maintenance
    if not hasattr(request.app.state, 'maintenance'):
        request.app.state.maintenance = Maintenance(request.app.state.db)
    return request.app.state.maintenance


@router.get('/database')
async def database_status(request: Request):
    return await database_manager(request).status()


@router.get('/database/progress')
async def database_progress(request: Request):
    if getattr(request.app.state,'compaction_pending',False):
        from ..compaction import job_progress
        return JSONResponse(job_progress(request.app.state.db.path),headers={'Cache-Control':'no-store'})
    manager=getattr(request.app.state,'maintenance',None)
    value=manager.progress() if manager else dict(running=False,status='idle',activity={})
    return JSONResponse(value,headers={'Cache-Control':'no-store'})


@router.get('/compaction')
async def compaction_status(request: Request):
    from ..compaction import status
    return status(request.app.state.db.path)


@router.post('/database/action')
async def database_action(request: Request, body: DatabaseAction):
    if getattr(request.app.state,'compaction_pending',False):
        raise HTTPException(409,'Compaction already requested')
    if body.action=='compact':
        if not body.confirm_compact:
            raise HTTPException(422,'Confirm backup, shutdown, offline compaction and restart')
        manager=database_manager(request)
        troubles=getattr(request.app.state,'troubleshooting',None)
        if manager.running or (troubles and (troubles.lock.locked() or troubles.task and not troubles.task.done())):
            raise HTTPException(409,'Wait for active maintenance or troubleshooting to finish')
        from ..compaction import request as request_compaction
        try:
            job=request_compaction(request.app.state.db.path,manager.settings())
        except (RuntimeError,OSError) as exc:
            raise HTTPException(409,str(exc))
        request.app.state.compaction_pending=True
        manager.running=True  # Prevent the daily scheduler starting during shutdown.
        return job
    if body.action=='force-maintenance' and not body.confirm_purge:
        raise HTTPException(422,'Confirm permanent retention cleanup without an initial backup')
    try:
        return database_manager(request).trigger(body.action)
    except RuntimeError as exc:
        raise HTTPException(409,str(exc))


@router.post('/database/settings')
async def database_settings(request: Request, body: MaintenanceSettings):
    values=body.model_dump()
    for key,value in values.items():
        minimum = 60 if key=='maintenance_backup_seconds' else 1
        maximum = 3600 if key=='maintenance_backup_seconds' else 100 if key=='maintenance_backup_keep' else 3650
        if key != 'maintenance_enabled' and not minimum <= value <= maximum:
            raise HTTPException(422,'Retention must be 1–3650 days; backup count 1–100; backup time limit 60–3600 seconds')
    db=request.app.state.db
    with db.transaction("database_settings"):
        try:
            for key,value in values.items():
                db._conn.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,json.dumps(value)))
            db._conn.commit()
        except Exception:
            db._conn.rollback()
            raise
    db.add_event('INFO','Database maintenance settings saved')
    return {'saved':True,'settings':values}
