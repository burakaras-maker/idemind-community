// SPDX-License-Identifier: MPL-2.0
// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.
// Local integration fixture, never deployed. The library owns OAuth codes, keys, grants and tokens.
import Provider, { errors } from 'oidc-provider';
import { generateKeyPairSync, randomBytes } from 'node:crypto';
import { readFileSync } from 'node:fs';
import http from 'node:http';
import https from 'node:https';
import assert from 'node:assert/strict';

const config = JSON.parse(readFileSync(0, 'utf8'));
const {issuer, origin, upstream, identities, secret}=config;
const tls={key: config.key,cert:config.chain};
const resource=origin+'/mcp';
const scopes='design:read design:memory design:write';
const key=generateKeyPairSync('rsa',{modulusLength:2048}).privateKey.export({format:'jwk'});
const settings={
  cookies:{keys:[randomBytes(48).toString('hex')]},
  clients:[{client_id:'studio', client_secret:secret, redirect_uris:[origin+'/account/callback'],
    token_endpoint_auth_method:'client_secret_post', response_types:['code'],grant_types:['authorization_code']},
    {client_id:'desktop', redirect_uris:[origin+'/desktop/callback'], token_endpoint_auth_method:'none',
      response_types:['code'], grant_types:['authorization_code']}],
  jwks:{keys:[{...key,use:'sig',alg:'RS256',kid:'local-acceptance'}]},
  features:{devInteractions:{enabled:false},resourceIndicators:{
      enabled:true,
      useGrantedResource:async()=>config.useGranted,
      getResourceServerInfo:async(ctx,id)=>{
        if(id!==resource) throw new errors.InvalidTarget();
        return {scope:scopes,audience:resource,accessTokenFormat:'jwt',accessTokenTTL:900,
          jwt:{sign:{alg:'RS256',kid:'local-acceptance'}}};
      }}},
  pkce:{required:()=>true},
  interactions:{url:(ctx,i)=>'/interaction/'+i.uid},
  findAccount:async(ctx,id)=>Object.hasOwn(identities,id)?{accountId:id,claims:async()=>({sub:id})}:undefined
};
const p=new Provider(issuer,settings);
const handle=p.callback();
for (const event of ['server_error','authorization.error','grant.error'])p.on(event,(ctx,err)=>{
  console.error('provider-event',event,err?.constructor?.name,err?.error||'');
});
async function interaction(req,res){
  const {uid,prompt,params,session,grantId}=await p.interactionDetails(req,res);
  assert.equal(req.url,'/interaction/'+uid);
  assert(['login','consent'].includes(prompt.name));
  res.setHeader('Cache-Control','no-store');
  if(req.method==='GET'){
    res.setHeader('Content-Type','application/json');
    res.end(JSON.stringify({prompt:prompt.name,client:params.client_id,scopes:params.scope}));return;
  }
  assert.equal(req.method,'POST');
  assert.equal(req.headers.origin,issuer);
  assert.equal(req.headers['content-type'],'application/json');
  let b='';for await(const part of req){b+=part;assert(b.length<2048);}
  let {user,password,action}=JSON.parse(b);
  if(action==='cancel')return p.interactionFinished(req,res,{error:'access_denied'},{mergeWithLastSubmission:false});
  if(prompt.name==='login'){
    assert.equal(action,'login');
    if(!Object.hasOwn(identities,user)||identities[user]!==password){res.writeHead(403);res.end();return}
    return p.interactionFinished(req,res,{login:{accountId:user}},{mergeWithLastSubmission:false});
  }
  assert.equal(action,'consent');
  const grant=grantId?await p.Grant.find(grantId):new p.Grant({accountId:session.accountId,clientId:params.client_id});
  const details=prompt.details;
  if(details.missingOIDCScope)grant.addOIDCScope(details.missingOIDCScope.join(' '));
  if(details.missingOIDCClaims)grant.addOIDCClaims(details.missingOIDCClaims);
  for(const [id,names] of Object.entries(details.missingResourceScopes||{})){
    assert.equal(id,resource);grant.addResourceScope(id,names.join(' '));
  }
  const saved=await grant.save();
  return p.interactionFinished(req,res,{consent:{grantId:saved}},{mergeWithLastSubmission:true});
}
const op=https.createServer(tls,(req,res)=>{
  if(req.headers.host!==new URL(issuer).host){res.writeHead(400);res.end();return;}
  if(req.url.startsWith('/interaction/'))interaction(req,res).catch(e=>{
    console.error('interaction-error',e?.code||e?.constructor?.name);if(!res.headersSent)res.writeHead(400);res.end();
  });else handle(req,res);
});
const service=https.createServer(tls,(req,res)=>{
  if(req.headers.host!==new URL(origin).host){res.writeHead(400);res.end();return;}
  const proxy=http.request({method:req.method,headers:req.headers,host:'127.0.0.1',port:upstream,path:req.url},r=>{
    res.writeHead(r.statusCode,r.headers);r.pipe(res);
  });
  proxy.on('error',()=>{if(!res.headersSent)res.writeHead(502);res.end()});
  req.pipe(proxy);
});
op.listen(Number(new URL(issuer).port),'127.0.0.1');
service.listen(Number(new URL(origin).port),'127.0.0.1');
// Local test only. Avoid surviving an interrupted parent.
setTimeout(()=>{op.close();service.close();process.exit(1)},180000).unref();
