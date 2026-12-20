/* SPDX-License-Identifier: MPL-2.0
 * This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */
/* A conversation receipt, never another live workspace. No network or storage. */
(()=>{
  'use strict';
  const object=x=>x!==null&&typeof x==='object'&&!Array.isArray(x),own=(x,k)=>object(x)&&Object.prototype.hasOwnProperty.call(x,k);
  const fail=code=>Object.assign(new Error(code),{code});
  const bounded=x=>typeof x==='string'&&/^[A-Za-z0-9_.:-]{1,200}$/.test(x);
  const integer=(x,min)=>Number.isSafeInteger(x)&&x>=min;
  const same=(a,b)=>JSON.stringify(a)===JSON.stringify(b);
  function binding(x,navigation){
    const keys=['project_id','selected_artifact_id','artifact_sha256','observed_project_revision',...(navigation?['navigation_generation']:[])];
    if(!object(x)||!same(Object.keys(x).sort(),[...keys].sort())||!bounded(x.project_id)||!integer(x.observed_project_revision,1))throw fail('invalid_receipt');
    const empty=navigation&&x.selected_artifact_id===null&&x.artifact_sha256===null;
    if(!empty&&(!bounded(x.selected_artifact_id)||typeof x.artifact_sha256!=='string'||!/^[a-f0-9]{64}$/.test(x.artifact_sha256)))throw fail('invalid_receipt');
    if(navigation&&!integer(x.navigation_generation,0))throw fail('invalid_receipt');
    return Object.fromEntries(keys.map(k=>[k,x[k]]));
  }
  function receipt(x){
    if(!object(x)||x.kind!=='idemind.live-workspace-update'||!bounded(x.widget_instance_id)||!bounded(x.command_id)||!bounded(x.request_key)||x.render_required!==false||typeof x.state!=='string'||!/^[-a-z_]{1,64}$/.test(x.state))throw fail('invalid_receipt');
    const result={widget_instance_id:x.widget_instance_id,command_id:x.command_id,request_key:x.request_key,source_binding:binding(x.source_binding,true),target:binding(x.target,false),state:x.state};
    if(x.state==='applied'){
      const applied=binding(x.applied_binding,true),target=Object.fromEntries(Object.keys(result.target).map(k=>[k,applied[k]])),source=result.source_binding;
      const changed=['project_id','selected_artifact_id','artifact_sha256'].some(k=>applied[k]!==source[k]);
      if(!same(target,result.target)||applied.navigation_generation<source.navigation_generation||changed&&applied.navigation_generation<=source.navigation_generation)throw fail('invalid_receipt');
    }
    return result;
  }
  function publicData(value,depth=0){
    if(depth>3||!object(value))throw fail('invalid_result');
    // Explicit public errors always win over text or private compatibility data.
    if(value.isError===true||value.ok===false||value.structuredContent?.ok===false)throw fail(value.error?.code||value.structuredContent?.error?.code||'receipt_failed');
    if(own(value,'structuredContent'))return publicData(value.structuredContent,depth+1);
    if(own(value,'ok')){if(value.ok!==true||!object(value.data))throw fail('invalid_result');return value.data;}
    const content=typeof value.content==='string'?value.content:Array.isArray(value.content)&&value.content.length===1&&value.content[0]?.type==='text'?value.content[0].text:null;
    if(typeof content==='string'&&content.length<=16384){let parsed;try{parsed=JSON.parse(content);}catch(_){throw fail('invalid_result');}return publicData(parsed,depth+1);}
    throw fail('invalid_result');
  }
  function decode(value,metadata){
    if(value!==undefined&&value!==null){
      // Inspect before trying metadata, including errors inside canonical text.
      try{return publicData(value);}catch(error){if(error.code!=='invalid_result')throw error;if(own(value,'ok')||own(value,'structuredContent')||own(value,'content')||value.isError)throw error;}
    }
    const candidates=['call_tool_result','mcp_tool_result'].filter(k=>own(metadata,k)).map(k=>publicData(metadata[k]));
    if(!candidates.length)throw fail('invalid_result');
    if(candidates.some(x=>!same(x,candidates[0])))throw fail('receipt_mismatch');
    return candidates[0];
  }
  function label(value,fallback){return typeof value==='string'?value.replace(/[\u0000-\u001f\u007f]/g,'').replace(/\s+/g,' ').trim().slice(0,100)||fallback:fallback;}
  function identity(x){return {widget_instance_id:x.widget_instance_id,command_id:x.command_id,request_key:x.request_key,source_binding:x.source_binding,target:x.target};}
  let origin=null,ready=false,disposed=false,blocked=false,queued=null,pinned=null,current=null,timer=null,epoch=0,attempts=0,deadline=0,inflight=false,sequence=0;
  let intersection=typeof IntersectionObserver!=='function',observer=null;
  const pending=new Map(),$=id=>document.getElementById(id);
  let hostLocale=null,renderedState='unverified';
  const locale=()=>String(hostLocale||document.documentElement.lang||'tr').toLowerCase().startsWith('tr');
  const text=(tr,en)=>locale()?tr:en;
  function applyLocale(host){if(typeof host?.locale==='string'&&/^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$/.test(host.locale)&&host.locale.length<=80){hostLocale=host.locale;render(renderedState);}}
  function render(state){
    renderedState=state;
    $('reply-card').setAttribute('data-state',state);
    const lines={
      pending:[text('Panel güncellemesi bekleniyor.','Panel update pending.'),text('Açık panelden gelen sonuç henüz alınmadı.','The open panel has not acknowledged the update yet.')],
      applied:[text('Açık panel güncellendi.','The open panel was updated.'),text('Panel, bu görselin yüklenmesini doğruladı.','The panel acknowledged loading this visual.')],
      rejected:[text('Panel güncellemesi uygulanmadı.','The panel update was not applied.'),text('Panelin seçimi veya durumu değişmiş olabilir. Aynı sohbetten devam edebilirsin.','The panel selection or state may have changed. Continue in this conversation.')],
      expired:[text('Güncelleme kaydının süresi doldu.','The update receipt expired.'),text('Panelin son durumu doğrulanamadı.','The latest panel state could not be verified.')],
      failed:[text('Panel güncellemesi doğrulanamadı.','The panel update could not be verified.'),text('Aynı sohbetten devam edebilirsin.','Continue in this conversation.')],
      unknown:[text('Panel güncellemesinin durumu bilinmiyor.','The panel update status is unknown.'),text('Başarılı güncelleme kaydı alınmadı.','No successful update receipt was received.')],
      unverified:[text('Panel güncellemesi henüz doğrulanmadı.','The panel update has not been verified.'),text('Güncel duruma aynı sohbetten devam edebilirsin.','Continue in this conversation for the current status.')]
    };
    const line=lines[state]||lines.unknown;$('status').textContent=line[0];$('detail').textContent=line[1];
  }
  function stop(){if(timer!==null){clearTimeout(timer);timer=null;}++epoch;}
  function errorState(error){return ['live_view_unavailable','live_view_receipt_unavailable','live_view_receipt_expired'].includes(error.code)?'expired':'failed';}
  function consume(value,metadata,{observation=false}={}){
    const body=decode(value,metadata),next=receipt(body);
    if(pinned&&!same(identity(next),pinned))throw fail('receipt_mismatch');
    if(!pinned){if(observation)throw fail('invalid_receipt');pinned=identity(next);deadline=Date.now()+28000;}
    // Late host replay cannot regress a terminal receipt or revive polling.
    if(current&&current.state!=='pending'){if(next.state!=='pending'&&next.state!==current.state)throw fail('receipt_mismatch');return;}
    current=next;
    if(!observation){$('project').textContent=label(body.reply_card?.project_label,text('Tasarım','Design'));$('artifact').textContent=label(body.reply_card?.artifact_label,text('Görsel','Visual'));}
    render(['pending','applied','rejected'].includes(next.state)?next.state:'unknown');
    if(next.state!=='pending')stop();else schedule(0);
  }
  function post(message){window.parent.postMessage({jsonrpc:'2.0',...message},origin||'*');}
  function rpc(method,params,timeout=3000){
    return new Promise((resolve,reject)=>{const id='reply-card:'+ ++sequence;const clock=setTimeout(()=>{pending.delete(id);reject(fail('receipt_timeout'));},timeout);pending.set(id,{resolve,reject,clock,method});try{post({id,method,params});}catch(_){pending.delete(id);clearTimeout(clock);reject(fail('bridge_failed'));}});
  }
  const visible=()=>document.visibilityState==='visible'&&intersection;
  function schedule(delay){
    if(!ready||disposed||blocked||inflight||timer!==null||!visible()||current?.state!=='pending'||attempts>=8||Date.now()>=deadline)return;
    timer=setTimeout(()=>{timer=null;observe();},Math.min(delay,Math.max(0,deadline-Date.now())));
  }
  async function observe(){
    if(!ready||disposed||blocked||!visible()||inflight||current?.state!=='pending'||attempts>=8||Date.now()>=deadline)return;
    const ticket=epoch;++attempts;inflight=true;
    const args={widget_instance_id:pinned.widget_instance_id,command_id:pinned.command_id,request_key:pinned.request_key,expected_binding:pinned.source_binding,target:pinned.target};
    try{
      const response=await rpc('tools/call',{name:'get_workspace_update_receipt',arguments:args},Math.min(3000,deadline-Date.now()));
      if(disposed||ticket!==epoch||!visible())return;
      consume(response,null,{observation:true});
    }catch(error){if(!disposed&&ticket===epoch&&visible()){blocked=true;render(errorState(error));stop();}}
    finally{inflight=false;schedule(ticket===epoch?3500:0);}
  }
  function accept(value,metadata){if(blocked)return;try{consume(value,metadata);}catch(error){blocked=true;render(errorState(error));stop();}}
  function dispose(){disposed=true;queued=null;stop();observer?.disconnect();for(const entry of pending.values()){clearTimeout(entry.clock);entry.reject(fail('disposed'));}pending.clear();}
  window.addEventListener('message',event=>{
    const m=event.data;if(event.source!==window.parent||!object(m)||m.jsonrpc!=='2.0'||origin&&event.origin!==origin)return;
    if(pending.has(m.id)){
      const request=pending.get(m.id),hasResult=own(m,'result'),hasError=own(m,'error');
      if(hasResult===hasError||own(m,'method')||hasError&&(!object(m.error)||!Number.isInteger(m.error.code)||typeof m.error.message!=='string'))return;
      if(request.method==='ui/initialize'){
        const r=m.result;if(hasResult&&(!object(r)||r.protocolVersion!=='2026-01-26'||!object(r.hostCapabilities)||!object(r.hostInfo)||typeof r.hostInfo.name!=='string'||typeof r.hostInfo.version!=='string')){pending.delete(m.id);clearTimeout(request.clock);request.reject(fail('bridge_failed'));return;}
        if(hasResult)origin=event.origin;
      }
      pending.delete(m.id);clearTimeout(request.clock);if(hasError)request.reject(fail('bridge_failed'));else request.resolve(m.result);return;
    }
    if(!ready){if(!disposed&&m.method==='ui/notifications/tool-result'){try{const serialized=JSON.stringify(m.params);if(serialized.length<=16384)queued={value:JSON.parse(serialized),origin:event.origin};}catch(_){}}return;}
    if(m.method==='ui/resource-teardown'){dispose();if(m.id!==undefined)post({id:m.id,result:{}});return;}
    if(disposed)return;
    if(m.method==='ui/notifications/tool-result')accept(m.params);
    if(m.method==='ui/notifications/tool-cancelled'){render('failed');dispose();}
    if(m.method==='ui/notifications/host-context-changed')applyLocale(m.params);
  });
  window.addEventListener('openai:set_globals',event=>{
    if(disposed)return;const g=event.detail?.globals;
    if(!object(g)||!own(g,'toolOutput')&&!own(g,'toolResponseMetadata'))return;
    const value=own(g,'toolOutput')?g.toolOutput:window.openai?.toolOutput,metadata=g.toolResponseMetadata??window.openai?.toolResponseMetadata;
    if(ready)accept(value,metadata);else queued={value,metadata,legacy:true};
  });
  document.addEventListener('visibilitychange',()=>{if(!visible())stop();else schedule(0);});
  if(typeof IntersectionObserver==='function'){
    observer=new IntersectionObserver(entries=>{if(disposed)return;const entry=entries.find(x=>x.target===$('reply-card'));if(!entry)return;intersection=entry.isIntersecting===true&&entry.intersectionRatio>0;if(!visible())stop();else schedule(0);});
    observer.observe($('reply-card'));
  }
  window.addEventListener('pagehide',dispose);
  if(window.openai?.toolOutput!==undefined||window.openai?.toolResponseMetadata!==undefined)queued={value:window.openai.toolOutput,metadata:window.openai.toolResponseMetadata,legacy:true};
  rpc('ui/initialize',{appInfo:{name:'Idemind reply receipt',version:'1.0.0'},appCapabilities:{availableDisplayModes:['inline']},protocolVersion:'2026-01-26'},10000).then(result=>{
    if(disposed)return;ready=true;post({method:'ui/notifications/initialized',params:{}});
    applyLocale(result.hostContext);
    const initial=queued;queued=null;if(initial&&(initial.legacy||initial.origin===origin))accept(initial.value,initial.metadata);
  }).catch(()=>{if(!disposed){queued=null;render('failed');stop();}});
})();
