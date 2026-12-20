# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Isolated Idemind Community OAuth acceptance. Only synthetic data. No host trust changes."""
import argparse, asyncio, base64, datetime, hashlib, importlib.metadata, ipaddress
import json, os, re, secrets, shutil, socket, ssl, subprocess, sys, tempfile, time
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import parse_qs,urlsplit,urljoin
import certifi,httpx
from cryptography import x509
from cryptography.x509.oid import NameOID,ExtendedKeyUsageOID
from cryptography.hazmat.primitives import hashes,serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

base=Path(__file__).resolve().parent
cli=argparse.ArgumentParser()
cli.add_argument('--app',type=Path,default=base/'source')
cli.add_argument('--report',type=Path,default=base/'results.json')
cli.add_argument('--selection',type=Path)
cli.add_argument('--output',type=Path)
cli.add_argument('--node')
cli.add_argument('--field',default='fill',choices=['fill','width','height','fontSize','lineHeight'])
cli.add_argument('--value',default='#3456ef')
cli.add_argument('--use-granted',action='store_true')
args=cli.parse_args()
if not __debug__ or bool(args.selection)!=bool(args.output):raise SystemExit('Run without -O. Supply --selection and --output together.')
args.app=args.app.resolve(strict=True)
def port():
    with socket.socket() as s:
        s.bind(('127.0.0.1',0));return s.getsockname()[1]
ports=set()
while len(ports)<3: ports.add(port())
issuer=f'https://localhost:{ports.pop()}'
origin=f'https://127.0.0.1:{ports.pop()}'
upstream=ports.pop()
resource=origin+'/mcp'
identities={name:secrets.token_urlsafe(32) for name in ('user-one','user-two')}
secret=secrets.token_urlsafe(32)
metadata={'python':sys.version.split()[0],'node':subprocess.check_output(['node','--version'],text=True).strip(),
 'oidc-provider':json.loads((base/'node_modules/oidc-provider/package.json').read_bytes())['version'],
 'mcp':importlib.metadata.version('mcp'),'provider_use_granted_resource':args.use_granted,
 'input':hashlib.sha256((args.app/'designer_brain/web.py').read_bytes()).hexdigest(),
 'started_utc':datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds'),'checks':[]}
def mark(s):
    metadata['checks'].append(s)
    print('PASS',s,flush=True)
def make_tls():
    ca=rsa.generate_private_key(public_exponent=65537,key_size=2048)
    leaf=rsa.generate_private_key(public_exponent=65537,key_size=2048)
    dn=lambda name:x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,name)])
    now=datetime.datetime.now(datetime.timezone.utc)
    def new(name,key):
        return (x509.CertificateBuilder().subject_name(dn(name)).issuer_name(dn('Local acceptance CA'))
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now-datetime.timedelta(minutes=1)).not_valid_after(now+datetime.timedelta(minutes=8)))
    root=new('Local acceptance CA',ca).add_extension(x509.BasicConstraints(ca=True,path_length=0),True)
    root=root.add_extension(x509.KeyUsage(True,False,False,False,False,True,True,False,False),True)
    root=root.sign(ca,hashes.SHA256())
    crt=new('localhost',leaf).add_extension(x509.BasicConstraints(ca=False,path_length=None),True)
    crt=crt.add_extension(x509.SubjectAlternativeName([x509.DNSName('localhost'),x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]),False)
    crt=crt.add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),False)
    crt=crt.sign(ca,hashes.SHA256())
    enc=serialization.Encoding.PEM
    key=leaf.private_bytes(enc,serialization.PrivateFormat.PKCS8,serialization.NoEncryption())
    return root.public_bytes(enc),crt.public_bytes(enc),key
def close_process(p):
    if p.poll() is None:
        p.terminate()
        try:p.wait(timeout=6)
        except subprocess.TimeoutExpired:p.kill();p.wait(timeout=6)
def spawn(cmd,cwd,env,config=None):
    p=subprocess.Popen(cmd,cwd=cwd,env=env,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,
                       stdin=subprocess.PIPE if config else subprocess.DEVNULL,
                       creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    stack.callback(close_process,p)
    if config:p.stdin.write(json.dumps(config).encode());p.stdin.close()
    return p
def client():
    return stack.enter_context(httpx.Client(verify=sslctx,timeout=10,trust_env=False,follow_redirects=False))
def ready(p,url):
    c=client()
    for _ in range(160):
        if p.poll() is not None:
            bad=p.stderr.read().decode('utf-8','replace').splitlines()
            print('failed startup categories',[(l[:75]) for l in bad if re.match(r'^(?:TypeError|Error|ValueError|SyntaxError|ModuleNotFoundError):',l)][:2]);raise RuntimeError('startup')
        try:
            r=c.get(url)
            if r.status_code==200:return r
        except httpx.ConnectError:pass
        time.sleep(.15)
    raise TimeoutError('loopback readiness')
def start_app():
    proc=spawn([sys.executable,'-B','community.py','serve','--transport','streamable-http','--host','127.0.0.1','--port',str(upstream)],args.app,appenv)
    j=ready(proc,origin+'/healthz').json()
    assert j['status']=='ok'
    metadata['version']=j['version']
    return proc
def next_location(r):
    assert r.status_code in (302,303,307,308),(r.url.path[:17],r.status_code)
    location=urljoin(str(r.url),r.headers['Location'])
    assert location.startswith(issuer+'/') or location.startswith(origin+'/')
    return location
def interact(c,r,user,deny=False):
    pending=[]
    for _ in range(10):
        if r.status_code==200:
            assert r.url.path.startswith('/interaction/')
            step=r.json()['prompt']
            assert step in ('login','consent')
            pending.append(step)
            action='cancel' if deny else step
            data={'action':action}
            if action=='login':data.update(user=user,password=identities[user])
            r=c.post(str(r.url),json=data,headers={'Origin':issuer})
            continue
        u=next_location(r)
        if u.startswith(origin+'/'):
            assert pending==(['login'] if deny else ['login','consent']),pending
            return u
        r=c.get(u)
    raise AssertionError('OAuth redirects')
def signin(user,deny=False):
    c=client()
    r=c.get(origin+'/account/login?view=studio')
    u=next_location(r)
    q=parse_qs(urlsplit(u).query)
    assert q['code_challenge_method']==['S256'] and q['resource']==[resource]
    assert set(q['scope'][0].split())=={'design:read','design:memory'}
    u=interact(c,r,user,deny)
    assert u.startswith(origin+'/account/callback?')
    cb=c.get(u)
    if deny:
        assert cb.status_code==400 and '__Host-idemind-session' not in c.cookies
        studio((c,''),'brands',expected=403)
        return
    assert cb.status_code in (302,303),('Callback',cb.status_code,'code' in parse_qs(urlsplit(u).query))
    assert next_location(cb)==origin+'/studio'
    cookie=cb.headers['Set-Cookie'].lower()
    assert 'secure' in cookie and 'httponly' in cookie and 'samesite=lax' in cookie
    res=c.get(origin+'/studio')
    csrf=re.search('<meta name="csrf" content="([^"]+)"',res.text)
    assert res.status_code==200 and csrf
    return c,csrf[1]
def access(user):
    c=client()
    verifier=secrets.token_urlsafe(48)
    state=secrets.token_urlsafe(32)
    redirect=origin+'/desktop/callback'
    params={'scope':'design:read design:write design:memory','client_id':'desktop','redirect_uri':redirect,
      'response_type':'code','code_challenge_method':'S256','resource':resource,'state':state,
      'code_challenge':base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')}
    u=interact(c,c.get(provider['authorization_endpoint'],params=params),user)
    assert u.startswith(redirect+'?')
    q=parse_qs(urlsplit(u).query)
    assert q['state']==[state] and q.get('iss',[issuer])==[issuer]
    r=c.post(provider['token_endpoint'],data={'client_id':'desktop','grant_type':'authorization_code',
      'code':q['code'][0],'redirect_uri':redirect,'code_verifier':verifier,'resource':resource})
    assert r.status_code==200 and r.json()['token_type'].lower()=='bearer'
    return r.json()['access_token']
def studio(s,op,expected=200,**params):
    c,csrf=s
    r=c.post(origin+'/studio/actions',headers={'X-CSRF-Token':csrf,'Origin':origin},json={'op':op,**params})
    assert r.status_code==expected,(op,r.status_code)
    return r.json()

async def browse(user,write=False,expect=None):
    token=access(user)
    async with httpx.AsyncClient(verify=sslctx,trust_env=False,headers={'Authorization':'Bearer '+token}) as c:
        async with streamable_http_client(resource,http_client=c) as (rd,wr,_):
            async with ClientSession(rd,wr) as s:
                await s.initialize()
                assert {'list_brands','create_brand','start_project'}<={t.name for t in (await s.list_tools()).tools}
                async def call(tool,**a):
                    result=await s.call_tool(tool,a)
                    assert not result.isError and result.structuredContent.get('ok'),(tool,result.isError, list((result.structuredContent or {}).keys()))
                    return result.structuredContent['data']
                found=await call('list_brands')
                if expect:
                    assert any(b['id']==expect for b in found);return
                assert found==[]
                if write:
                    b=await call('create_brand',name='Local fixture')
                    project=await call('start_project',brand_id=b['id'],title='Sample design',brief='Inspect selected layer properties.',request_key='local-fixture-1')
                    return b['id'], project['id']
def import_selection(session,project):
    sample=args.selection.read_bytes()
    assert 0<len(sample)<=150000
    original=json.loads(sample)
    assert isinstance(original,dict) and original.get('nodes')
    result=studio(session,'open',project=project,offset=0)
    rev=result['rev']
    imported=studio(session,'save',project=project,rev=rev,system=original)
    first=studio(session,'open',project=project,offset=0)
    assert first['system']==original and first['rev']==rev+1==imported['rev']
    mark('Studio import and read-back')
    updated=first['system']
    field=args.field
    node=next(row for row in updated['nodes'] if (not args.node or row['id']==args.node) and field in row['properties'])
    value=args.value
    if field=='fill':
        assert re.fullmatch(r'#[a-fA-F0-9]{6}',value)
        value=value.lower()
        t={'$type':'color','$value':{'colorSpace':'srgb','components':[x/255 for x in bytes.fromhex(value[1:])]}}
    elif field=='lineHeight':
        value=float(value);t={'$type':'number','$value':value}
    else:
        value=float(value);t={'$type':'dimension','$value':{'value':value,'unit':'px'}}
    assert 'fixture' not in updated['tokens']
    updated['tokens']['fixture']={'target':t}
    node['bindings'][field]='fixture.target'
    if field=='fill' and node['kind']=='rectangle':
        updated['tokens']['width']={'$type':'dimension','$value':{'value':222,'unit':'px'}}
        node['bindings']['width']='width'
    saved=studio(session,'save',project=project,rev=imported['rev'],system=updated)
    assert saved['rev']==rev+2
    assert any(c['node']==node['id'] and c['field']==field and c['expected']==value for c in saved['changes'])
    studio(session,'save',expected=409,project=project,rev=rev,system=original)
    mark('Saved binding, detected difference and rejected stale update')
    metadata['selection']={'sha256':hashlib.sha256(sample).hexdigest(),'count':len(original['nodes']),'binding':field}
    return updated
def accept():
    global stack,sslctx,appenv,provider
    with ExitStack() as stack:
        work=Path(stack.enter_context(tempfile.TemporaryDirectory(dir=base)))
        root,cert,key=make_tls()
        sslctx=ssl.create_default_context(cadata=root.decode())
        # A throwaway, process-only copy of certifi. Neither installed CA stores nor packages are changed.
        trust=work/'ca'
        shutil.copytree(Path(certifi.where()).parent,trust/'certifi',ignore=shutil.ignore_patterns('__pycache__'))
        (trust/'certifi/cacert.pem').write_bytes(root)
        env={k:v for k,v in os.environ.items() if k.upper() in {'PATH','SYSTEMROOT','WINDIR','TEMP','TMP','PATHEXT','COMSPEC','SYSTEMDRIVE','LANG'}}
        appenv=dict(env,PYTHONPATH=str(trust),PYTHONUTF8='1',DESIGNER_DB=str(work/'app.db'),DESIGNER_LOGIN_RATE_MODE='global',
          DESIGNER_OAUTH_ISSUER=issuer,DESIGNER_RESOURCE_URL=resource,DESIGNER_WEB_ORIGIN=origin,
          DESIGNER_WEB_CLIENT_ID='studio',DESIGNER_WEB_CLIENT_SECRET=secret)
        op=spawn([shutil.which('node'),str(base/'provider.mjs')],base,env,dict(identities=identities,secret=secret,key=key.decode(),
            chain=cert.decode(),upstream=upstream,origin=origin,issuer=issuer,useGranted=args.use_granted))
        provider=ready(op,issuer+'/.well-known/openid-configuration').json()
        assert provider['issuer']==issuer and provider['jwks_uri'].startswith(issuer+'/')
        assert 'S256' in provider['code_challenge_methods_supported'] and 'client_secret_post' in provider['token_endpoint_auth_methods_supported']
        mark('TLS discovery, PKCE S256 and confidential post')
        appenv['DESIGNER_JWKS_URL']=provider['jwks_uri']
        app=start_app()
        mark('Community behind local HTTPS proxy')
        anon=client()
        gate=anon.get(resource)
        assert gate.status_code==401
        discovery=re.search('resource_metadata="([^"]+)"',gate.headers['www-authenticate'])
        assert discovery and discovery[1].startswith(origin+'/.well-known/oauth-protected-resource')
        doc=anon.get(discovery[1]).json()
        assert doc['resource']==resource and doc['authorization_servers']==[issuer]
        assert set(doc['scopes_supported'])=={'design:read','design:write','design:memory'}
        mark('Protected resource challenge and discovery point to the local issuer')
        studio((anon,''),'brands',expected=403)
        mark('Anonymous access requires sign-in')
        alpha,beta=identities
        a=signin(alpha)
        assert not studio(a,'brands')['items']
        mark('Studio login and consent, verified session cookie, view empty catalog')
        signin(beta,deny=True)
        mark('User cancellation returns no session')
        brand,project=asyncio.run(browse(alpha,True))
        mark('Remote MCP desktop OAuth with real PKCE, list tools, create brand and project')
        assert any(i['id']==brand for i in studio(a,'brands')['items'])
        assert studio(a,'open',project=project)['title']=='Sample design'
        mark('Same identity across desktop and Studio')
        b=signin(beta)
        assert not studio(b,'brands')['items']
        studio(b,'open',expected=403,project=project)
        asyncio.run(browse(beta))
        mark('Second identity isolated in Studio and MCP')
        bc,token=b
        acct=bc.get(origin+'/account')
        assert acct.status_code==200 and '/account/logout' in acct.text
        result=bc.post(origin+'/account/logout',data={'csrf':token},headers={'Origin':origin})
        assert result.status_code==200 and '__Host-idemind-session' not in bc.cookies
        studio(b,'brands',expected=403)
        assert studio(a,'open',project=project)['title']=='Sample design'
        mark('Account logout clears only that session')
        if args.selection: expected=import_selection(a,project)
        close_process(app)
        start_app()
        studio(a,'brands',expected=403)
        restored=signin(alpha)
        record=studio(restored,'open',project=project)
        assert record['title']=='Sample design'
        asyncio.run(browse(alpha,expect=brand))
        mark('Sessions invalidated on restart, fresh Studio and desktop login restore the project')
        if args.selection:
            assert record['system']==expected
            data=json.dumps(record['system'],ensure_ascii=False,allow_nan=False,separators=(',',':')).encode()
            args.output.write_bytes(data)
            metadata['selection']['result_sha256']=hashlib.sha256(data).hexdigest()
            mark('Saved system survived restart, exported fresh server response')
if __name__=='__main__':
    try:accept()
    except Exception as err:
        import traceback
        tb=traceback.extract_tb(err.__traceback__)
        compact=[str(t.lineno)+'/'+t.name for t in tb if Path(t.filename).name==Path(__file__).name]
        print('Failure',type(err).__name__,compact,str(err)[:170] if isinstance(err,AssertionError) else '')
        metadata['failure']={'type':type(err).__name__,'steps':compact}
        raise SystemExit(1)
    finally:
        args.report.write_text(json.dumps(metadata,indent=2)+'\n',encoding='utf8')
