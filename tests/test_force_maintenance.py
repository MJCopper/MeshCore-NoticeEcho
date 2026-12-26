"""Explicit no-backup retention preserves delivery evidence and ordinary backup policy."""
from pathlib import Path
from unittest.mock import patch
import httpx
import pytest

from app.maintenance import Maintenance, backup
from test_maintenance import db, history, sql
from test_troubleshooting import environment


@pytest.mark.asyncio
async def test_force_purges_to_saved_limits_without_backup_and_preserves_anchors(db):
    obsolete=history(db);anchor=history(db);pending=history(db,identity='pending',status='failed')
    snapshot=backup(db,7)
    db.set_setting('maintenance_last_backup',snapshot)
    db.set_setting('maintenance_history_days',30)
    db.set_setting('maintenance_enabled',False)
    manager=Maintenance(db)
    with patch('app.maintenance.backup',side_effect=AssertionError('must skip initial backup')):
        manager.trigger('force-maintenance');await manager.task
    assert manager.last['status']=='success' and manager.last['backup_skipped']
    assert manager.last['settings_used']['maintenance_history_days']==30
    assert {r['id'] for r in sql(db,'SELECT id FROM service_history')}=={anchor,pending}
    assert manager.last['deleted']['service_history']==1
    assert db.get_setting('maintenance_last_backup')==snapshot
    assert Path(snapshot['path']).exists()
    assert not db.get_setting('maintenance_last_run')  # Does not replace daily backup schedule.


@pytest.mark.asyncio
async def test_force_still_checks_database_health_before_database_deletion(db):
    history(db);history(db);manager=Maintenance(db)
    with patch('app.maintenance.verify',side_effect=RuntimeError('unhealthy database')):
        manager.trigger('force-maintenance');await manager.task
    assert manager.last['status']=='failed' and len(sql(db,'SELECT * FROM service_history'))==2


@pytest.mark.asyncio
async def test_force_prunes_backups_before_health_check_and_retains_verified_snapshot(db):
    import shutil
    good=backup(db,7);directory=Path(good['path']).parent
    db.set_setting('maintenance_last_backup',good);db.set_setting('maintenance_backup_keep',1)
    shutil.copyfile(good['path'],directory/'noticeecho-20200101T000000Z-old.db')
    manager=Maintenance(db)
    with patch('app.maintenance.verify',side_effect=RuntimeError('health failure')):
        manager.trigger('force-maintenance');await manager.task
    assert manager.last['status']=='failed'
    assert list(directory.glob('*.db'))==[Path(good['path'])]


@pytest.mark.asyncio
async def test_force_requires_confirmation_at_api_and_sends_no_radio_messages(environment):
    app=environment
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        assert (await client.post('/troubleshoot/database/action',json={'action':'force-maintenance'})).status_code==422
        assert not hasattr(app.state,'maintenance')
        result=await client.post('/troubleshoot/database/action',json={'action':'force-maintenance','confirm_purge':True})
        assert result.status_code==200
        await app.state.maintenance.task
        assert app.state.maintenance.last['backup_skipped']
        assert not app.state.tx.sent


@pytest.mark.asyncio
async def test_normal_maintenance_retains_backup_requirement(db):
    history(db);history(db);manager=Maintenance(db)
    with patch('app.maintenance.backup',side_effect=RuntimeError('no space')):
        manager.trigger('maintenance');await manager.task
    assert manager.last['status']=='failed'
    assert len(sql(db,'SELECT * FROM service_history'))==2
