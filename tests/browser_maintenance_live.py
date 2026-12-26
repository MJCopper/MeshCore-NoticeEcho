"""Responsive live-progress rendering using controlled in-memory worker snapshots."""
import json
import os
from pathlib import Path
import sys
import tempfile
from datetime import datetime,timezone
from urllib.parse import urlsplit
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright
from test_troubleshooting import environment
from app.web.routes import router
from app.maintenance import Maintenance,activity

root=Path(tempfile.mkdtemp(prefix='noticeecho-live-progress-browser-'))
fixture=environment.__wrapped__();app=next(fixture);db=app.state.db;app.include_router(router)
manager=Maintenance(db);app.state.maintenance=manager
manager.running=True;manager.last={'action':'maintenance','status':'running','started':datetime.now(timezone.utc).isoformat()}
db.maintenance_job_pass=3
client=TestClient(app);errors=[];results=[]
with sync_playwright() as p:
 browser=p.chromium.launch(executable_path=os.environ.get('PLAYWRIGHT_CHROMIUM_EXECUTABLE'),headless=True,args=['--no-sandbox'])
 page=browser.new_page();page.on('pageerror',lambda exc:errors.append(str(exc)))
 def local(route):
  req=route.request;url=urlsplit(req.url)
  if url.hostname!='noticeecho.test':route.abort();return
  response=client.request(req.method,url.path,content=req.post_data,headers={'content-type':req.headers.get('content-type','')})
  route.fulfill(status=response.status_code,body=response.content,content_type=response.headers.get('content-type','text/html'))
 page.route('**/*',local)
 for theme in ('dark','light'):
  db.set_setting('appearance',theme)
  for width in (390,1440):
   page.set_viewport_size({'width':width,'height':1000})
   activity(db,'cleanup',table='service_history',phase='batch committed',batch_size=25,
            scanned={'service_history':500},deleted={'service_history':120},deferred=[{'table':'events','reason':'Busy'}])
   page.goto('http://noticeecho.test/settings/database',wait_until='networkidle')
   page.wait_for_function("document.getElementById('database-live-progress').textContent.includes('120 deleted')")
   assert '500 scanned' in page.locator('#database-live-progress').inner_text()
   assert 'Maintenance pass: 3' in page.locator('#database-live-progress').inner_text()
   assert 'Deferred events: Busy' in page.locator('#database-live-progress').inner_text()
   assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
   page.screenshot(path=str(root/f'{theme}-{width}-cleanup.png'),full_page=True)
   activity(db,'backup',copied_pages=370,total_pages=1000,remaining_pages=630,percent=37)
   page.evaluate('refreshMaintenanceProgress()')
   page.wait_for_function("document.getElementById('database-copy-progress').value===37&&!document.getElementById('database-copy-progress').hidden")
   assert '370/1000 pages' in page.locator('#database-live-progress').inner_text()
   page.screenshot(path=str(root/f'{theme}-{width}-backup.png'),full_page=True)
   activity(db,'reducing history metadata',changed=42,saved_bytes=123456,batch_size=10)
   page.evaluate('refreshMaintenanceProgress()')
   page.wait_for_function("document.getElementById('database-live-progress').textContent.includes('42 records · 123456 bytes saved')")
   assert page.locator('#database-copy-progress').is_hidden()
   results.append(dict(theme=theme,width=width,stages=['cleanup','backup','metadata']))
 assert not errors,errors
 assert not app.state.tx.sent
 browser.close()
fixture.close()
(root/'results.json').write_text(json.dumps(dict(layouts=results,javascript_errors=errors,radio_submissions=0),indent=2))
print(json.dumps(dict(layouts=len(results),stage_checks=12,javascript_errors=errors,radio_submissions=0,artifacts=str(root))))
