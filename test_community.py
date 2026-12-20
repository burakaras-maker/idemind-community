# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Offline acceptance checks. All records live in temporary SQLite databases."""
import asyncio
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image
from designer_brain import BrainStore
from designer_brain.auth import tenant_for
from designer_brain.server import create_server

ROOT=Path(__file__).resolve().parent

class Local(unittest.TestCase):
    def setUp(self):
        self.area=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db=self.area/"test.sqlite3"
        self.enterContext(patch.dict(os.environ,{"IDEMIND_STUDIO":"1","IDEMIND_DISPLAY_PREVIEW_WRITES":"1",
            "DESIGNER_DB":str(self.db),"IDEMIND_EDITION":"community"}))

    def test_penpot_dimensions(self):
        from designer_brain.studio.system import inspect

        props = dict(width=222.0000088214873, height=110, fill="#3456EF", fontSize=12.0001)
        node = dict(id="layer", kind="rectangle", parent=None, name="Sample", properties=props,
                    bindings=dict(width="w", height="h", fill="ink", fontSize="size"))
        def px(n):
            return {"$type":"dimension","$value":{"value":n,"unit":"px"}}
        ink = {"$type":"color","$value":{"colorSpace":"srgb","components":[52/255,86/255,239/255]}}
        system = dict(nodes=[node], tokens=dict(w=px(222), h=px(110), ink=ink, size=px(12)), components={})
        self.assertEqual([d["field"] for d in inspect(system)], ["fontSize"])
        props.update(width=222.01, height=109.99, fill="#3456FE", fontSize=12)
        self.assertEqual({d["field"] for d in inspect(system)}, {"width","height","fill"})

    def test_cli(self):
        command=[sys.executable,str(ROOT/"community.py")]
        run=subprocess.run(command+["call","list_brands","--local-user","local"],capture_output=True,
                           text=True,check=True,timeout=45)
        self.assertEqual(json.loads(run.stdout),{"ok":True,"data":[]})
        self.assertTrue(self.db.is_file())
        refused=subprocess.run(command+["serve","--transport","streamable-http","--local-user","local"],
                               capture_output=True,timeout=30)
        self.assertNotEqual(refused.returncode,0)
        self.assertIn(b'HTTP does not accept',refused.stderr)

    def test_stdio(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        async def exercise():
            cfg=StdioServerParameters(command=sys.executable,
                  args=[str(ROOT/"community.py"),"serve","--local-user","local"],
                  env={"DESIGNER_DB":str(self.db),"PYTHONDONTWRITEBYTECODE":"1"})
            async with stdio_client(cfg) as (rx,tx):
                async with ClientSession(rx,tx) as session:
                    await session.initialize()
                    names={x.name for x in (await session.list_tools()).tools}
                    self.assertTrue({"list_brands","create_brand","start_project","list_artworks",
                                     "show_design_workspace","get_design_context"}<=names)
                    result=await session.call_tool("create_brand",{"name":"Local test"})
                    self.assertFalse(result.isError)
                    listed=await session.call_tool("list_brands",{})
                    self.assertEqual(listed.structuredContent['data'][0]['name'],'Local test')
        asyncio.run(asyncio.wait_for(exercise(),timeout=60))

    def test_preview_reopen_and_isolation(self):
        stream=io.BytesIO()
        Image.new('RGB',(64,64),'blue').save(stream,format='PNG')
        raw=stream.getvalue()
        encoded=base64.b64encode(raw).decode()
        digest=hashlib.sha256(raw).hexdigest()
        owner=tenant_for("local","one")
        with BrainStore(self.db,owner) as s:
            brand=s.create_brand("Local test")["id"]
            project=s.start_project(brand,"Sample","Single test preview","create")["id"]
            art=s.add_artifact(project,"sample.png","asset://local/sample",digest,"add",1)
            payload=s._display_preview_payload(project,art["id"],digest,2,"save","fixture","image/png",1,1)
            result=s._commit_display_preview(payload,"save",dict(sha256=digest,derived=True,
                 data_url="data:image/png;base64,"+encoded))
            self.assertEqual(result["preview_sync"]["state"],"verified")
        async def reopen():
            host=create_server(self.db,local_user="one")
            preview=await host.call_tool("show_design_workspace",
                dict(project_id=project,selected_artifact_id=art["id"],open_panel=True))
            self.assertFalse(preview.isError)
            self.assertIn(encoded,json.dumps(preview.model_dump(by_alias=True,mode="json")))
            other=create_server(self.db,local_user="two")
            names=await other.call_tool("list_brands",{})
            self.assertEqual(names[1]["data"],[])
            denied=await other.call_tool("show_design_workspace",
                dict(project_id=project,selected_artifact_id=art["id"],open_panel=True))
            self.assertTrue(denied.isError)
            self.assertNotIn(encoded,str(denied))
        asyncio.run(reopen())


    def test_optional_http_studio(self):
        from starlette.testclient import TestClient
        from designer_brain.auth import AuthConfig, SCOPES
        from designer_brain.server import http_app
        from designer_brain.web import WebConfig, SESSION_COOKIE
        from types import SimpleNamespace
        import secrets,time
        subject=tenant_for("local","web-test")
        nonce=secrets.token_hex(24)
        origin='https://studio.invalid'
        class StandIn:
            async def verify_token(self,token):
                return SimpleNamespace(subject=subject,scopes=SCOPES) if token==nonce else None
        auth=AuthConfig(origin+"/issuer",origin+"/mcp",origin+"/keys")
        server=create_server(self.db,auth=auth,verifier=StandIn())
        web=WebConfig(origin,"test",secrets.token_hex(32))
        app=http_app(server,auth,self.db,web_config=web)
        with TestClient(app,base_url=origin) as client:
            self.assertEqual(client.get('/healthz').json()['status'],'ok')
            self.assertIn(origin+'/mcp',client.get('/').text)
            self.assertEqual(client.get('/account').status_code,200)
            self.assertEqual(client.get('/studio').status_code,200)
            self.assertEqual(client.get('/studio/assets/studio.js').status_code,200)
            self.assertEqual(client.get('/mcp').status_code,401)
            self.assertEqual(client.get('/plans').status_code,404)
            def action(**body):
                return client.post('/studio/actions',json=body,
                            headers={'origin':origin,'x-csrf-token':nonce})
            self.assertEqual(action(op="brands").status_code,403)
            app.state.account_web.sessions[nonce]=dict(subject=subject,token=nonce,csrf=nonce,
                   access_revision=0,expires=time.time()+300,expiry=time.monotonic()+300)
            client.cookies.set(SESSION_COOKIE,nonce)
            self.assertEqual(action(op="brands").json()['items'],[])
            with BrainStore(self.db,subject) as store:
                b=store.create_brand('Local test')['id']
                project=store.start_project(b,'Sample','Test only','sample')['id']
            self.assertEqual(action(op="brands").json()['items'][0]['id'],b)
            self.assertEqual(action(op="projects",brand=b).json()['items'][0]['id'],project)
            system=dict(tokens={"Heading":{"$value":"Inter","$type":"fontFamily"}},nodes=[],components={})
            self.assertEqual(action(op='save',project=project,rev=0,system=system).json()['rev'],1)
            self.assertEqual(action(op='open',project=project).json()['system'],system)
            self.assertEqual(action(op='save',project=project,rev=0,system=system).status_code,409)
            self.assertEqual(client.post('/studio/actions',json={'op':'brands'},
                             headers={'origin':origin}).status_code,403)

if __name__=="__main__":
    unittest.main(verbosity=2)
