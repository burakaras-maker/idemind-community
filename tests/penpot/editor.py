# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Acceptance test against Penpot and the real Community plugin, using generated content."""
import base64, hashlib, http.server, json, os, re, runpy, ssl, subprocess, tempfile, threading, time
from pathlib import Path
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright,expect
root=Path(__file__).resolve().parents[2]
origin='http://localhost:9001'
issuer='https://localhost:9467'
files={'/manifest.json','/icon.png','/index.html','/plugin.js'}
seen=set()
class Plugin(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        p=urlsplit(self.path).path
        if p=='/':p='/index.html'
        if p not in files:return self.send_error(404)
        b=(root/'penpot'/p[1:]).read_bytes()
        self.send_response(200)
        self.send_header('Access-Control-Allow-Origin','*')
        self.send_header('Content-Type',{'.html':'text/html','.png':'image/png','.json':'application/json','.js':'text/javascript'}[Path(p).suffix])
        self.send_header('Content-Length',str(len(b)))
        self.end_headers()
        seen.add(p)
        self.wfile.write(b)
    def log_message(self,*a):pass

def host(folder):
    key=folder/'loop.key'
    crt=folder/'loop.crt'
    def openssl(*args,data=None):
        return subprocess.check_output(['openssl',*args],input=data,stderr=subprocess.DEVNULL)
    openssl('req','-x509','-newkey','rsa:2048','-nodes','-subj','/CN=localhost','-addext','subjectAltName=DNS:localhost','-keyout',key,'-out',crt,'-days','1')
    pub=openssl('pkey','-pubin','-outform','der',data=openssl('x509','-in',crt,'-pubkey','-noout'))
    ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(crt,key)
    srv=http.server.ThreadingHTTPServer(('127.0.0.1',9467),Plugin)
    srv.socket=ctx.wrap_socket(srv.socket,server_side=True)
    threading.Thread(target=srv.serve_forever,daemon=True).start()
    return srv,base64.b64encode(hashlib.sha256(pub).digest()).decode()

def rpc(api,method,data):
    r=api.post(origin+'/api/main/methods/'+method,headers={'Accept':'application/json','Origin':origin},data=data,timeout=20000)
    if not r.ok:
        code=r.json().get('code','') if r.headers.get('content-type','').startswith('application/json') else 'http'
        raise RuntimeError((method,r.status,str(code)[:70]))
    return r.json()

def launch(page,ctx):
    deadline=time.monotonic()+170
    while time.monotonic()<deadline:
        try:
            r=ctx.request.get(origin+'/api/main/methods/get-profile',headers={'Accept':'application/json'},timeout=3500)
            if r.status in [200,401,403,405] and 'json' in r.headers.get('content-type',''):break
        except Exception:pass
        time.sleep(2)
    else:raise RuntimeError('Penpot failed to start')
    demo=rpc(ctx.request,'create-demo-profile',{'skipOnboarding':True})
    me=rpc(ctx.request,'login-with-password',{'email':demo['email'],'password':demo['password']})
    art=rpc(ctx.request,'create-file',{'name':'Sample board','projectId':me['defaultProjectId']})
    print('Real demo profile and private file ready')
    link=origin+'/?screen=workspace&team-id='+me['defaultTeamId']+'&file-id='+art['id']
    page.goto(link,wait_until='domcontentloaded')
    view=page.get_by_test_id('viewport')
    view.wait_for(state='visible',timeout=48000)
    print('Workspace loaded')
    btn=page.get_by_role('button',name='Rectangle (R)')
    if btn.is_visible():btn.click()
    else:page.keyboard.press('r')
    rect=view.bounding_box()
    x,y=rect['x']+258,rect['y']+245
    page.mouse.move(x,y)
    page.mouse.down()
    page.mouse.move(x+185,y+110,steps=14)
    page.mouse.up()
    page.keyboard.press('Control+Alt+p')
    search=page.get_by_placeholder('Write a plugin URL')
    search.fill(issuer+'/manifest.json')
    def click(label):
        page.get_by_role('button',name=re.compile('^'+label+'$',re.I)).click()
    click('Install')
    click('Allow')
    page.get_by_text(re.compile('^(Try plugin|Open)$',re.I),exact=True).last.click()
    end=time.monotonic()+24
    while time.monotonic()<end:
        for frame in page.frames:
            if frame.url.startswith(issuer+'/') and frame.locator('#export').is_visible():
                print('Idemind installed and running in the editor')
                return frame
        page.wait_for_timeout(250)
    raise RuntimeError('Plugin frame missing')

def check(page,frame,folder):
    def press(id):
        frame.locator('#'+id).click()
    def exp(name):
        with page.expect_download(timeout=12000) as event:press('export')
        p=folder/name
        event.value.save_as(p)
        return json.loads(p.read_bytes())
    def load(doc):
        path=folder/'system.json'
        path.write_text(json.dumps(doc))
        frame.locator('input').set_input_files(path)
        expect(frame.locator('#result')).to_have_text('Check the selected layers.')
    inspect=runpy.run_path(str(root/'designer_brain/studio/system.py'))['inspect']
    data=exp('first.json')
    assert inspect(data)==[] and len(data['nodes'])==1
    node=data['nodes'][0]
    print('SYNTHETIC_SELECTION',json.dumps(data,separators=(',',':')))
    assert node['kind']=='rectangle' and 'fill' in node['properties']
    print('Selection accepted by Community',node['kind'],node['properties'])
    saved=folder/'persisted.json'
    check_report=folder/'session.json'
    subprocess.run(['/tmp/app/bin/python','-B',root/'tests/penpot/verify.py',
        '--app',root,'--selection',folder/'first.json','--output',saved,'--report',check_report],
        timeout=120,check=True)
    assert len(json.loads(check_report.read_bytes())['checks'])>=14
    data=json.loads(saved.read_bytes())
    assert node['id']==data['nodes'][0]['id']
    assert len(inspect(data))==2
    load(data)
    assert frame.locator('#apply').is_disabled()
    press('check')
    expect(frame.locator('#result')).to_have_text('2 edits proposed.')
    assert exp('unchanged.json')['nodes'][0]['properties']==node['properties']
    press('check')
    expect(frame.locator('#apply')).to_be_enabled()
    press('apply')
    expect(frame.locator('#result')).to_contain_text('2 edits applied.')
    applied=exp('after.json')
    props=applied['nodes'][0]['properties']
    print('Actual export',props,'same layer',applied['nodes'][0]['id']==node['id'])
    assert applied['nodes'][0]['id']==node['id'] and props['fill'].lower()=='#3456ef' and abs(props['width']-222)<0.001
    assert inspect(applied)==[]
    print('Re-export confirms color and width',props['fill'],props['width'])
    press('check')
    expect(frame.locator('#result')).not_to_have_text('')
    print('No-op result',frame.locator('#result').inner_text())
    noop=frame.locator('#result').inner_text()=='0 edits proposed.' and frame.locator('#apply').is_disabled()
    data['tokens']['width']['$value']['value']=310
    load(data)
    press('check')
    expect(frame.locator('#result')).to_contain_text('Could not complete.')
    assert frame.locator('#apply').is_disabled()
    print('Stale edit prevented')
    press('make')
    expect(frame.locator('#result')).to_contain_text('Created a Penpot component.')
    press('instance')
    expect(frame.locator('#result')).to_contain_text('Placed a linked instance.')
    copy=exp('copy.json')
    assert inspect(copy)==[] and copy['nodes'][0]['id']!=node['id']
    print('Local component and linked instance passed')
    assert noop,'Checking unchanged document must not offer new edits'
    
with tempfile.TemporaryDirectory() as loc,sync_playwright() as pw:
    srv,spki=host(Path(loc))
    browser=pw.chromium.launch(channel='chrome',headless=True,args=['--ignore-certificate-errors-spki-list='+spki,'--enable-unsafe-swiftshader'])
    ctx=browser.new_context(viewport={'width':1500,'height':970},accept_downloads=True,locale='en-US')
    page=ctx.new_page()
    page.set_default_timeout(10500)
    problems=[]
    page.on('pageerror',lambda e:problems.append(e.name))
    try:
        frame=launch(page,ctx)
        check(page,frame,Path(loc))
    except Exception as exc:
        print('Fetched',sorted(seen),'Page errors',problems[:5])
        for f in page.frames:
            if f.url.startswith(issuer+'/') and f.locator('#result').count():
                print('Plugin feedback',f.locator('#result').inner_text()[:160])
        print('UI',re.sub(r'[\w.-]+@[\w.-]+','profile',page.locator('body').inner_text())[:460])
        raise
    finally:
        browser.close()
        srv.shutdown()
