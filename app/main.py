"""FastAPI application: lifespan wiring + web UI routes."""
from __future__ import annotations

import asyncio
import logging
import time
import os
from pathlib import Path
from contextlib import asynccontextmanager

from fastapi import FastAPI

from .config import load_bootstrap
from .db import Database
from .maintenance import Maintenance
from .logging_setup import setup_logging
from .diagnostic_logs import ProcessLogs
from .troubleshooting import Troubleshooting, utc
from .web.troubleshooting_routes import router as troubleshooting_router
from .poller import BomPoller
from .rfs.poller import RFSPoller
from .rfs.web import router as rfs_router
from .traffic.poller import TrafficPoller
from .traffic.web import router as traffic_router
from .transmit import TransmitManager
from .watchdog import Liveness
from .web.routes import router

logger = logging.getLogger("wx_echo.main")


async def _heartbeat(liveness: Liveness) -> None:
    """Refresh the liveness heartbeat while the event loop is healthy."""
    while True:
        liveness.beat()
        await asyncio.sleep(5)


async def _startup_radio(tx: TransmitManager) -> None:
    await tx.reconfigure()


async def _delivery_bookkeeping(db):
    while True:
        try:
            db.flush_deferred()
        except Exception:
            logger.warning('Delivery bookkeeping waiting for database recovery', exc_info=True)
        await asyncio.sleep(5)


async def _compaction_shutdown(app):
    while True:
        server=getattr(app.state,'server',None)
        if server is not None and getattr(app.state,'compaction_pending',False):
            await asyncio.sleep(1)  # Complete the initiating HTTP response first.
            server.should_exit=True
            return
        await asyncio.sleep(.2)


@asynccontextmanager
async def lifespan(app: FastAPI):
    cfg = load_bootstrap()
    setup_logging()
    process_logs = ProcessLogs(Path(cfg.db_path).parent / "wxecho-process.jsonl" if cfg.db_path != ":memory:" else None)
    process_logs.install()
    logger.info("starting NoticeEcho (db=%s)", cfg.db_path)

    db = Database(cfg.db_path)
    if db.fresh_install:
        from .geography import configuration, KEY
        db.set_setting(KEY, configuration())
        db.set_setting("bom_enabled", False)
    tx = TransmitManager(db)
    poller = BomPoller(db, tx)
    rfs_poller = RFSPoller(db, tx)
    traffic_poller = TrafficPoller(db, tx)

    app.state.process_logs = process_logs
    app.state.started_epoch = time.time()
    app.state.started_at = utc()
    db.set_setting("diagnostic_previous_start", db.get_setting("diagnostic_last_start", ""))
    db.set_setting("diagnostic_last_start", app.state.started_at)
    db.set_setting("diagnostic_restart_count", int(db.get_setting("diagnostic_restart_count", 0)) + 1)
    app.state.cfg = cfg
    app.state.db = db
    app.state.tx = tx
    app.state.poller = poller
    app.state.rfs_poller = rfs_poller
    app.state.traffic_poller = traffic_poller

    app.state.troubleshooting = Troubleshooting(app)
    app.state.maintenance = Maintenance(db)
    app.state.maintenance.start()

    # Liveness watchdog: force a restart if the event loop ever wedges.
    liveness = Liveness(stall_seconds=90.0)
    liveness.start()
    beat_task = asyncio.create_task(_heartbeat(liveness))
    app.state.liveness = liveness

    tx.start()
    bookkeeping_task = asyncio.create_task(_delivery_bookkeeping(db))
    compaction_task = asyncio.create_task(_compaction_shutdown(app))
    startup_task = asyncio.create_task(_startup_radio(tx))
    app.state.startup_task = startup_task
    poller.start()
    rfs_poller.start()
    traffic_poller.start()

    try:
        yield
    finally:
        logger.info("shutting down NoticeEcho")
        liveness.stop()          # first: never force-exit during a clean shutdown
        beat_task.cancel()
        bookkeeping_task.cancel()
        compaction_task.cancel()
        try:
            await compaction_task
        except asyncio.CancelledError:
            pass
        try:
            await bookkeeping_task
        except asyncio.CancelledError:
            pass
        if not startup_task.done():
            startup_task.cancel()
        await app.state.maintenance.close()
        await app.state.troubleshooting.close()
        await traffic_poller.stop()
        await rfs_poller.stop()
        await poller.stop()
        compacting=getattr(app.state,'compaction_pending',False)
        drained=True
        if compacting:
            deadline=time.monotonic()+120
            while tx.queue_depth or tx._active_notice is not None:
                if time.monotonic()>=deadline:
                    drained=False;break
                await asyncio.sleep(.1)
        await tx.stop()
        db.close()
        process_logs.close()
        if compacting:
            from .compaction import paths,write
            write(paths(cfg.db_path)['closed'],dict(token=os.environ.get('NOTICE_ECHO_SUPERVISOR_TOKEN'),ready=drained))


def create_app() -> FastAPI:
    app = FastAPI(title="Meshcore NoticeEcho", lifespan=lifespan)
    from fastapi.responses import JSONResponse
    @app.middleware('http')
    async def compaction_gate(request,call_next):
        if getattr(request.app.state,'compaction_pending',False) and request.url.path not in ('/healthz','/troubleshoot/compaction','/troubleshoot/database/progress'):
            return JSONResponse({'detail':'Database compaction requested; NoticeEcho is restarting'},status_code=503)
        return await call_next(request)
    from .web.geography_routes import router as geography_router
    from .web.notice_routes import router as notice_router
    app.include_router(notice_router)
    app.include_router(geography_router)
    app.include_router(router)
    app.include_router(rfs_router)
    app.include_router(traffic_router)
    app.include_router(troubleshooting_router)
    return app


app = create_app()


def main() -> None:
    import sys
    import uvicorn

    # On Windows, asyncio defaults to the ProactorEventLoop, but the MeshCore
    # serial layer (serial_asyncio) only works on the SelectorEventLoop. Without
    # this, MeshCore serial never connects on Windows ("no response").
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    cfg = load_bootstrap()
    if '--serve' not in sys.argv and cfg.db_path!=':memory:':
        from .compaction import supervise
        raise SystemExit(supervise(cfg.db_path,host=cfg.http_host,port=cfg.http_port))
    server=uvicorn.Server(uvicorn.Config(app,host=cfg.http_host,port=cfg.http_port,log_config=None))
    app.state.server=server
    server.run()


if __name__ == "__main__":
    main()
