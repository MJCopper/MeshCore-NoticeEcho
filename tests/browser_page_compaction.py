"""Real supervised compaction from Chromium, using an isolated DB with all services disabled."""
import json
from contextlib import closing
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from playwright.sync_api import sync_playwright
import httpx
from test_page_compaction import seed

root=Path(tempfile.mkdtemp(prefix='noticeecho-page-compaction-browser-'))
path=root/'noticeecho.db';seed(path)
with socket.socket() as sock:
    sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
base=f'http://127.0.0.1:{port}'
env=dict(os.environ,NOTICE_ECHO_DB=str(path),NOTICE_ECHO_HOST='127.0.0.1',NOTICE_ECHO_PORT=str(port),
         PYTHONPATH=os.pathsep.join(str(Path(p or '.').resolve()) for p in sys.path))
log=(root/'server.log').open('w')
process=subprocess.Popen([sys.executable,'-m','app.main'],env=env,stdout=log,stderr=subprocess.STDOUT)
results=[];errors=[]
try:
    deadline=time.monotonic()+30
    while time.monotonic()<deadline:
        try:
            if httpx.get(base+'/healthz',timeout=1).status_code==200:break
        except httpx.HTTPError:pass
        time.sleep(.1)
    else:raise RuntimeError('Server failed to start: '+(root/'server.log').read_text())
    with sync_playwright() as p:
        browser=p.chromium.launch(executable_path=os.environ.get('PLAYWRIGHT_CHROMIUM_EXECUTABLE'),headless=True,args=['--no-sandbox'])
        page=browser.new_page();page.on('pageerror',lambda exc:errors.append(str(exc)))
        for theme in ('dark','light'):
            with closing(sqlite3.connect(path)) as conn:
                conn.execute("UPDATE settings SET value=? WHERE key='appearance'",(json.dumps(theme),))
                conn.commit()
            for width in (390,1440):
                page.set_viewport_size({'width':width,'height':1000})
                page.goto(base+'/settings/database',wait_until='networkidle')
                button=page.get_by_role('button',name='Compact database and restart',exact=True)
                button.wait_for();page.wait_for_function("!document.getElementById('compact-database').disabled")
                before=httpx.get(base+'/troubleshoot/compaction').json()
                page.once('dialog',lambda dialog:dialog.dismiss());button.click()
                assert httpx.get(base+'/troubleshoot/compaction').json()==before
                page.once('dialog',lambda dialog:dialog.accept());button.click()
                page.wait_for_function("/Compaction completed|Compaction failed/.test(document.getElementById('compaction-status').textContent)",timeout=60000)
                after=httpx.get(base+'/troubleshoot/compaction').json()
                assert after['server_pid']!=before['server_pid'] and after['job']['status']=='success'
                assert after['job']['backup']['status']=='verified'
                assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
                page.screenshot(path=str(root/f'{theme}-{width}.png'),full_page=True)
                results.append(dict(theme=theme,width=width,before_pid=before['server_pid'],after_pid=after['server_pid'],
                                    reclaimed_bytes=after['job']['reclaimed_bytes']))
        assert not errors,errors
        browser.close()
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT COUNT(*) FROM transmit_log').fetchone()[0]==0
        assert conn.execute('SELECT transmitted_text FROM service_history').fetchone()[0]=='Exact radio text'
finally:
    process.terminate()
    try:process.wait(timeout=20)
    except subprocess.TimeoutExpired:process.kill();process.wait()
    log.close()
(root/'results.json').write_text(json.dumps(dict(layouts=results,javascript_errors=errors,radio_submissions=0),indent=2))
print(json.dumps(dict(layouts=len(results),javascript_errors=errors,radio_submissions=0,artifacts=str(root))))
