/* SPDX-License-Identifier: MPL-2.0
 * This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */
/* Request-correlated output observation. No provider, message or file discovery. */
(function(root){
  'use strict';
  const id=v=>typeof v==='string'&&/^[A-Za-z0-9_.:-]{1,128}$/.test(v),sha=v=>typeof v==='string'&&/^[0-9a-f]{64}$/.test(v);
  const reject=()=>{const e=new Error('Invalid creative workspace observation');e.code='invalid_presentation';throw e;};
  function previewRetentionMatches(artifact,preview){
    if(artifact.preview_retention==='durable'||preview.retention==='until_account_deletion')return artifact.preview_retention==='durable'&&preview.retention==='until_account_deletion'&&artifact.preview_expires_at===null&&preview.expires_at===null;
    return Number.isFinite(preview.expires_at)&&artifact.preview_expires_at===preview.expires_at;
  }
  function previewLive(artifact,now=Date.now()/1000){
    return artifact?.preview_state==='verified'&&(artifact.preview_retention==='durable'?artifact.preview_expires_at===null:Number.isFinite(artifact.preview_expires_at)&&artifact.preview_expires_at>now);
  }
  function panelState(artifact,revision=Number.MAX_SAFE_INTEGER){
    const value=artifact?.panel_state;if(value===undefined)return 'visible';
    if(!value||!['visible','archived'].includes(value.state)||!['legacy_default','caller_declared'].includes(value.basis)||value.deletes_files!==false||value.authorizes_execution!==false||!(value.basis==='legacy_default'?value.state==='visible'&&value.state_revision===null:Number.isSafeInteger(value.state_revision)&&value.state_revision>0&&value.state_revision<=revision))return null;
    return value.state;
  }
  function displayGroup(value,expected,snapshot){
    if(value==null)return null;
    const clean=text=>typeof text==='string'&&text===text.trim()&&text.length>0&&text.length<=80&&!/[\u0000-\u001f\u007f]/.test(text),coverage=value.label_coverage;
    if(value.schema_version!==1||!['recorded','unavailable'].includes(value.state)||!Number.isSafeInteger(value.metadata_revision)||value.metadata_revision<1||value.metadata_revision>snapshot.project.revision||value.namespace?.kind!=='presentation'||value.namespace.id!==expected.presentation_id||value.presentation_binding_sha256!==expected.binding_sha256||value.basis!=='caller_declared'||value.semantic_verified!==false||value.authorizes_execution!==false||coverage?.kind!=='presentation_page'||coverage.offset!==snapshot.offset||coverage.page_size!==20||!Number.isSafeInteger(coverage.total_labels)||coverage.total_labels<0||coverage.total_labels>100)return reject();
    if(value.state==='unavailable'){if('version_label'in value||'outputs'in value)return reject();return null;}
    if(!clean(value.version_label)||!Array.isArray(value.outputs)||value.outputs.length>20||value.outputs.length>coverage.total_labels)return reject();
    let previous=-1;for(const label of value.outputs){const slot=snapshot.slots.find(row=>row.index===label?.slot_index),artifact=snapshot.artifacts.find(row=>row.id===slot?.artifact_id);if(!Number.isSafeInteger(label?.slot_index)||label.slot_index<=previous||!slot||!artifact||label.artifact_id!==artifact.id||label.artifact_sha256!==artifact.sha256||!clean(label.output_label))return reject();previous=label.slot_index;}
    return value;
  }
  function entry(value){
    if(!value||!id(value.project_id)||!id(value.presentation_id)||!sha(value.binding_sha256)||typeof value.exclude_from_personalization!=='boolean'||value.production_personalization_eligible!==false||!Number.isSafeInteger(value.round_number)||value.round_number<1||value.round_number>4096||typeof value.created_at!=='string'||value.created_at.length>40||!Number.isSafeInteger(value.output_count)||value.output_count<0||value.output_count>100||value.page_size!==20||!['personal_workspace','brand_project'].includes(value.scope_kind)||value.generation_state!=='not_observed'||value.authorizes_execution!==false)return reject();
    const a=value.selected_original;
    if(a!==null&&(!a||!id(a.id)||!sha(a.sha256)||!Number.isSafeInteger(a.project_revision)||a.project_revision<1))return reject();
    let existing;
    if(Object.prototype.hasOwnProperty.call(value,'existing_outputs')){
      if(!Array.isArray(value.existing_outputs)||value.existing_outputs.length!==value.output_count||!value.existing_outputs.length)return reject();
      const ids=new Set(),hashes=new Set();
      existing=value.existing_outputs.map(ref=>{
        if(!ref||Object.keys(ref).sort().join('|')!=='artifact_id|project_revision|sha256'||!id(ref.artifact_id)||!sha(ref.sha256)||!Number.isSafeInteger(ref.project_revision)||ref.project_revision<1||ids.has(ref.artifact_id)||hashes.has(ref.sha256))return reject();
        ids.add(ref.artifact_id);hashes.add(ref.sha256);return {artifact_id:ref.artifact_id,sha256:ref.sha256,project_revision:ref.project_revision};
      });
    }
    return {project_id:value.project_id,presentation_id:value.presentation_id,binding_sha256:value.binding_sha256,exclude_from_personalization:value.exclude_from_personalization,production_personalization_eligible:false,round_number:value.round_number,created_at:value.created_at,output_count:value.output_count,page_size:20,scope_kind:value.scope_kind,selected_original:a?{id:a.id,sha256:a.sha256,project_revision:a.project_revision}:null,generation_state:'not_observed',authorizes_execution:false,...(existing?{existing_outputs:existing}:{})};
  }
  function observation(expected,value,nonce,offset,known=new Map()){
    const bound=entry(value);
    if(value.view!=='creative-presentation'||JSON.stringify(bound)!==JSON.stringify(expected)||value.request_nonce!==nonce||value.offset!==offset||!value.project||value.project.id!==expected.project_id||!id(value.project.brand_id)||!Number.isSafeInteger(value.project.revision)||value.project.revision<1||!Array.isArray(value.slots)||value.slots.length!==Math.max(0,Math.min(20,expected.output_count-offset))||!Array.isArray(value.artifacts)||value.artifacts.length>20||typeof value.snapshot_token!=='string'||!/^cp1:[0-9a-f]{64}$/.test(value.snapshot_token))return reject();
    if(value.next_offset!==(offset+20<expected.output_count?offset+20:null)||value.previous_offset!==(offset?Math.max(0,offset-20):null))return reject();
    const artifacts=new Map(),hashes=new Set(),bindings=new Map(known);
    for(const a of value.artifacts){
      if(!a||!id(a.id)||!sha(a.sha256)||a.project_id!==expected.project_id||a.brand_id!==value.project.brand_id||!Number.isSafeInteger(a.project_revision)||a.project_revision<1||a.project_revision>value.project.revision||typeof a.uri!=='string'||typeof a.name!=='string'||a.name.length>240||artifacts.has(a.id)||hashes.has(a.sha256))return reject();
      if(panelState(a,value.project.revision)===null)return reject();
      artifacts.set(a.id,a);hashes.add(a.sha256);
    }
    const used=new Set();
    value.slots.forEach((slot,n)=>{
      const index=offset+n;
      if(!slot||slot.exclude_from_personalization!==expected.exclude_from_personalization||slot.production_personalization_eligible!==false||slot.index!==index||slot.id!=='output-'+(index+1)||slot.registration_key!==(expected.existing_outputs?null:'wp:'+expected.presentation_id+':'+index)||!['awaiting_capture','registered_without_preview','preview_verified','unavailable'].includes(slot.status)||expected.existing_outputs&&slot.status==='awaiting_capture')return reject();
      if(slot.status==='awaiting_capture'||slot.status==='unavailable'){
        if(slot.artifact_id!==null||slot.delivery!==null)return reject();return;
      }
      const a=artifacts.get(slot.artifact_id),d=slot.delivery,s=d?.scope;
      if(!a||used.has(a.id)||d?.kind!=='idemind.artifact-delivery'||d.schema_version!==1||d.registration!=='registered'||s?.project_id!==expected.project_id||s.brand_id!==value.project.brand_id||s.artifact_id!==a.id||s.artifact_sha256!==a.sha256||s.artifact_project_revision!==a.project_revision||s.current_project_revision!==value.project.revision)return reject();
      const ref=expected.existing_outputs?.[index];
      if(expected.existing_outputs&&(!ref||ref.artifact_id!==a.id||ref.sha256!==a.sha256||ref.project_revision!==a.project_revision))return reject();
      const tuple=JSON.stringify([a.id,a.sha256,a.project_revision]);
      if(bindings.has(index)&&bindings.get(index)!==tuple)return reject();
      if(Array.from(bindings).some(([other,t])=>other!==index&&(JSON.parse(t)[0]===a.id||JSON.parse(t)[1]===a.sha256)))return reject();
      bindings.set(index,tuple);used.add(a.id);
      const p=d.preview;
      if(slot.status==='preview_verified'&&(!p||p.state!=='hash_verified'||!sha(p.sha256)||a.preview_state!=='verified'||!previewRetentionMatches(a,p)))return reject();
    });
    if(used.size!==artifacts.size)return reject();
    displayGroup(value.display_group,expected,value);
    return {value,bindings};
  }
  function roundPage(value,project,offset){
    if(!value||value.project_id!==project||!Number.isSafeInteger(value.total)||value.total<0||value.total>4096||value.page_size!==20||value.offset!==offset||!Number.isSafeInteger(offset)||offset<0||offset>4096||offset%20||!Array.isArray(value.items)||value.items.length!==Math.max(0,Math.min(20,value.total-offset))||value.next_offset!==(offset+20<value.total?offset+20:null)||value.previous_offset!==(offset?Math.max(0,offset-20):null))return reject();
    const ids=new Set(),items=value.items.map(row=>{
      if(!row||row.project_id!==project||!id(row.presentation_id)||ids.has(row.presentation_id)||!['available','unavailable'].includes(row.state))return reject();
      ids.add(row.presentation_id);
      return row.state==='available'?{...entry(row),state:'available'}:{project_id:project,presentation_id:row.presentation_id,state:'unavailable'};
    });
    return {...value,items};
  }
  function create({getState,call,unwrap,validatePreviews,onOpen,onDenied,onContext,document,session,onGallery=()=>{}}){
    const $=name=>document.getElementById(name),nodes=new Map();
    let bound=null,project=null,epoch=0,serial=0,offset=0,flight=false,timer=null,expiryTimer=null,blocked=false,disposed=false,known=new Map(),snapshot=null,verified=new Map(),groups=[],groupPage=null,groupFlight=null,groupError='',groupNotice='';
    const tr=()=>getState().locale==='tr',copy=(a,b)=>tr()?a:b;
    let galleryNotified=false,labelFloor=null;
    function hasOutputGallery(){return !!snapshot&&!blocked&&!!bound&&getState().project===bound.project_id&&snapshot.slots.length>0;}
    function notifyGallery(){const active=JSON.stringify([hasOutputGallery(),snapshot?.slots.map(s=>[s.artifact_id,panelState(effectiveArtifact(s),getState().revision)]),snapshot?.display_group,labelFloor]);if(active!==galleryNotified){galleryNotified=active;onGallery();}}
    function effectiveArtifact(slot){const artifact=snapshot?.artifacts.find(a=>a.id===slot?.artifact_id),fresh=getState().artifacts?.find(a=>a.id===artifact?.id&&a.sha256===artifact?.sha256);return fresh&&fresh.panel_state!==undefined&&getState().revision>=snapshot.project.revision?{...artifact,panel_state:fresh.panel_state}:artifact;}
    function visibleSlots(){return snapshot?.slots.filter(slot=>!slot.artifact_id||panelState(effectiveArtifact(slot),Math.max(snapshot.project.revision,getState().revision||0))==='visible')||[];}
    function containsArtifact(artifactId,hash){return !!snapshot?.slots.some(slot=>slot.artifact_id===artifactId&&snapshot.artifacts.some(a=>a.id===artifactId&&a.sha256===hash));}
    function displayLabel(artifactId,hash){
      const slot=snapshot?.slots.find(s=>s.artifact_id===artifactId),artifact=snapshot?.artifacts.find(a=>a.id===artifactId&&a.sha256===hash);if(!slot||!artifact||blocked||disposed)return null;
      const candidate=displayGroup(snapshot.display_group,bound,snapshot),group=labelFloor&&(labelFloor.state!=='recorded'||!candidate||candidate.metadata_revision<labelFloor.revision)?null:candidate,label=group?.outputs.find(row=>row.slot_index===slot.index&&row.artifact_id===artifactId&&row.artifact_sha256===hash);
      return group&&label?group.version_label+' · '+label.output_label:copy('Çıktı ','Output ')+(slot.index+1);
    }
    function clearTimer(){if(timer!==null)clearTimeout(timer);timer=null;}
    function clearPixels(){for(const node of nodes.values()){node.image.removeAttribute('src');node.image.hidden=true;node.button.disabled=true;node.stamp=null;}verified=new Map();snapshot=null;renderOutputNavigation();notifyGallery();}
    function reset(next){++epoch;clearTimer();if(expiryTimer!==null)clearTimeout(expiryTimer);expiryTimer=null;clearPixels();nodes.clear();$('pending-cards').replaceChildren();bound=next;offset=0;known=new Map();blocked=false;labelFloor=null;onContext();}
    function enabled(){return !!bound&&bound.output_count>0&&!disposed&&!blocked&&getState().enabled&&getState().project===bound.project_id;}
    function schedule(delay=15000){clearTimer();if(enabled()&&!flight)timer=setTimeout(()=>{timer=null;observe();},delay);}
    function wake(){renderGroups();if(!enabled()){clearTimer();return;}if(!flight&&timer===null)schedule(0);}
    function context(){return !blocked&&bound&&getState().project===bound.project_id?{project_id:bound.project_id,presentation_id:bound.presentation_id,binding_sha256:bound.binding_sha256,output_count:bound.output_count,request_base:bound.selected_original,exclude_from_personalization:bound.exclude_from_personalization,correlation_only:true,generation_state:'not_observed',authorizes_execution:false}:null;}
    function liveTargetToken(){return {project,epoch};}
    function followAcceptedTarget(data,target,ticket){
      const view=getState();
      // This is opt-in after one exact live command was acknowledged. Ordinary
      // reads and manual navigation never choose a different output round.
      if(disposed||blocked||!view.enabled||groupReadActive()||ticket?.project!==project||ticket.epoch!==epoch||target.project_id!==project||data?.project?.id!==project||view.selected!==target.selected_artifact_id||view.selectedHash!==target.artifact_sha256||view.revision!==target.observed_project_revision||data.project.revision!==target.observed_project_revision)return false;
      if(containsArtifact(target.selected_artifact_id,target.artifact_sha256)||bound?.existing_outputs?.some(ref=>ref.artifact_id===target.selected_artifact_id&&ref.sha256===target.artifact_sha256)||bound&&!snapshot&&!bound.existing_outputs)return false;
      let page;try{page=roundPage(data.presentation_groups,project,0);}catch(_){return false;}
      if(page.next_offset!==null||page.previous_offset!==null||page.items.length!==page.total||page.items.some(row=>row.state!=='available'))return false;
      const candidates=page.items.filter(row=>row.existing_outputs?.some(ref=>ref.artifact_id===target.selected_artifact_id&&ref.sha256===target.artifact_sha256));
      if(candidates.length!==1||candidates[0].presentation_id===bound?.presentation_id)return false;
      reset(entry(candidates[0]));groupNotice='';acceptGroups(page);$('pending-workspace').hidden=false;wake();return true;
    }
    function block(){++epoch;blocked=true;clearTimer();if(expiryTimer!==null)clearTimeout(expiryTimer);expiryTimer=null;clearPixels();groups=[];groupPage=null;groupError='';groupNotice='';$('presentation-groups').replaceChildren();$('presentation-groups').removeAttribute('data-identities');$('presentation-coverage').textContent='';$('presentation-navigation').setAttribute('aria-busy','false');$('pending-workspace').hidden=true;$('presentation-navigation').hidden=true;onContext();}
    // A request only locks its own lifecycle. An older scope may still settle
    // after another scope has initialized and started an independent read.
    function groupReadActive(){return !!groupFlight&&groupFlight.project===project&&groupFlight.epoch===epoch;}
    function renderGroups(){
      const nav=$('presentation-navigation'),select=$('presentation-groups');
      if(blocked||disposed||!groupPage){nav.hidden=true;return;}
      const rows=groupPage.items.slice();
      if(bound&&!rows.some(x=>x.presentation_id===bound.presentation_id))rows.unshift({...bound,state:'available',pinned:true});
      const optionRows=rows.map(row=>({id:row.presentation_id,disabled:row.state!=='available',label:row.state==='available'?(row.pinned?copy('Seçili · ','Selected · '):'')+copy('Çıktı turu ','Output round ')+row.round_number+' · '+row.output_count+copy(' çıktı · ',' outputs · ')+row.created_at:copy('Erişilemeyen çıktı turu','Unavailable output round')}));
      const identity=JSON.stringify(optionRows);
      if(select.getAttribute('data-identities')!==identity){
        select.replaceChildren();const blank=document.createElement('option');blank.value='';blank.textContent=copy('Çalışma turunu seç','Choose an output round');select.append(blank);
        for(const row of optionRows){const option=document.createElement('option');option.value=row.id;option.disabled=row.disabled;option.textContent=row.label;select.append(option);}
        select.setAttribute('data-identities',identity);
      }
      select.value=bound?.presentation_id||'';
      const active=getState().enabled&&getState().project===project,reading=groupReadActive();
      select.disabled=!active||reading;nav.hidden=groupPage.total<2&&groupPage.offset===0;
      nav.setAttribute('aria-busy',String(reading));
      $('presentation-groups-label').textContent=copy('Çıktı turları','Output rounds');
      const previous=$('rounds-previous'),next=$('rounds-next'),refresh=$('rounds-refresh');
      previous.textContent=copy('Önceki turlar','Previous rounds');next.textContent=copy('Sonraki turlar','Next rounds');refresh.textContent=copy('Tur listesini yenile','Refresh round list');
      previous.disabled=!active||reading||groupPage.previous_offset===null;next.disabled=!active||reading||groupPage.next_offset===null;refresh.disabled=!active||reading;
      const range=groupPage.items.length?copy('Turlar: ','Rounds: ')+(groupPage.offset+1)+'–'+(groupPage.offset+groupPage.items.length)+' / '+groupPage.total+'.':copy('Bu sayfada tur yok.','No rounds on this page.');
      $('presentation-coverage').textContent=[range,groupPage.next_offset!==null?copy('Daha fazla tur var.','More rounds are available.'):'',reading?copy('Tur listesi okunuyor.','Reading round list.'):'',groupError,groupNotice].filter(Boolean).join(' ');
    }
    function checkCurrentRound(page){
      if(bound){const current=page.items.find(x=>x.presentation_id===bound.presentation_id);if(current&&(current.state!=='available'||JSON.stringify(entry(current))!==JSON.stringify(bound)))return reject();}
    }
    function acceptGroups(page){
      checkCurrentRound(page);
      groupPage=page;groups=page.items.filter(x=>x.state==='available');groupError='';renderGroups();
    }
    async function readGroups(offset){
      const start=getState();if(groupReadActive()||blocked||disposed||!groupPage||!start.enabled||start.project!==project||offset===null)return;
      const ticket=epoch,target=project,request={project:target,epoch:ticket};
      const current=()=>!disposed&&!blocked&&epoch===ticket&&project===target&&getState().enabled&&getState().project===target&&['access','navigation','visibility','edit'].every(k=>getState()[k]===start[k]);
      groupFlight=request;groupError='';renderGroups();
      try{const result=await call('list_creative_presentations',{project_id:target,offset});if(!current())return;acceptGroups(roundPage(unwrap(result),target,offset));}
      catch(error){if(current()){
        if(['access_paused','authentication_required','insufficient_scope','not_found','context_invalidated','provenance_unproven','provenance_ineligible','provenance_excluded','evidence_mismatch','invalid_presentation'].includes(error?.code)){block();onDenied(error.code);}
        else groupError=copy('Tur listesi alınamadı. Seçili tur korunuyor.','Could not read output rounds. Your selected round is unchanged.');
      }}finally{if(groupFlight===request)groupFlight=null;renderGroups();}
    }
    function sync(data,{allowResume=false}={}){
      if(!data?.project?.id)return;
      if(project!==data.project.id){project=data.project.id;reset(null);groups=[];groupPage=null;groupError='';groupNotice='';}
      if(blocked&&!allowResume)return;
      if(blocked){blocked=false;++epoch;}
      if(data.presentation_groups){
        try{
          const first=roundPage(data.presentation_groups,project,0);
          // Even while another page is visible, fresh current-round denial
          // must take effect before preserving that page's navigation state.
          checkCurrentRound(first);
          // A background workspace result carries page one only. It must not
          // replace a page deliberately opened by the user or its selection.
          if(!groupReadActive()&&(!groupPage||groupPage.offset===0))acceptGroups(first);
        }catch(_){block();onDenied('invalid_presentation');return;}
      }
      // Host results can bootstrap identity, but never change live slots or
      // replace an already mounted same-project presentation behind the user.
      if(!bound){let seed=data.pending_presentation||groupPage?.total===1&&groups[0];if(seed){try{reset(entry(seed));}catch(_){block();return;}}}
      if(bound){const summary=data.pending_presentation?.presentation_id===bound.presentation_id?data.pending_presentation.display_group:data.presentation_groups?.items?.find(row=>row.presentation_id===bound.presentation_id)?.display_group;if(summary&&Number.isSafeInteger(summary.metadata_revision)&&summary.metadata_revision>0&&summary.metadata_revision<=data.project.revision&&(!labelFloor||summary.metadata_revision>=labelFloor.revision)){const valid=summary.schema_version===1&&summary.namespace?.kind==='presentation'&&summary.namespace.id===bound.presentation_id&&summary.presentation_binding_sha256===bound.binding_sha256&&summary.basis==='caller_declared'&&summary.semantic_verified===false&&summary.authorizes_execution===false&&summary.state==='recorded';labelFloor={revision:summary.metadata_revision,state:valid?'recorded':'unavailable'};}}
      $('pending-workspace').hidden=!bound||bound.output_count===0||blocked;
      if(bound&&data.pending_presentation&&data.pending_presentation.presentation_id!==bound.presentation_id)groupNotice=copy('Başka bir çıktı turu açıldı. Yukarıdan seçebilirsin; görüntülediğin sürüm ve taslağın korunur.','Another output round was opened. Choose it above; your displayed version and draft are preserved.');
      if(bound){$('pending-title').textContent=copy('Çıktılar','Outputs');if(!snapshot){$('pending-status').textContent=copy('Görsellerin panele ulaşması bekleniyor.','Waiting for the images to reach this panel.');$('pending-summary').textContent=copy('Görsel bekleniyor.','Waiting for an image.');}else render();}
      wake();
    }
    function slotCurrent(index,stamp,node){
      const slot=snapshot?.slots.find(x=>x.index===index),preview=verified.get(slot?.artifact_id),a=snapshot?.artifacts.find(x=>x.id===slot?.artifact_id);
      return !disposed&&!blocked&&bound&&getState().project===bound.project_id&&nodes.get(index)===node&&node.stamp===stamp&&['access','navigation','visibility','edit'].every(k=>getState()[k]===node.guards?.[k])&&getState().enabled&&slot?.status==='preview_verified'&&panelState(effectiveArtifact(slot),Math.max(snapshot.project.revision,getState().revision||0))==='visible'&&preview&&previewLive(a);
    }
    function displayedOutput(){
      const view=getState();
      if(!snapshot||!bound||blocked||disposed||view.project!==bound.project_id||view.selectedPreviewAvailable!==true||!sha(view.selectedHash))return null;
      return visibleSlots().find(slot=>slot.artifact_id===view.selected&&snapshot.artifacts.some(a=>a.id===slot.artifact_id&&a.sha256===view.selectedHash))||null;
    }
    function openSlot(index){
      const slot=snapshot?.slots.find(row=>row.index===index),node=nodes.get(index);
      if(!slot||!node||!node.ready||node.button.disabled||!slotCurrent(index,node.stamp,node))return;
      return onOpen(slot.artifact_id,snapshot.artifacts.find(a=>a.id===slot.artifact_id)?.sha256);
    }
    function adjacentOutput(step){
      const current=displayedOutput();if(!current)return null;
      const sequence=visibleSlots(),index=sequence.indexOf(current);return sequence[index+step]||null;
    }
    function renderOutputNavigation(){
      const nav=$('output-navigation'),current=displayedOutput();
      const sequence=visibleSlots(),position=sequence.indexOf(current);
      nav.hidden=!current||sequence.length<2||snapshot.previous_offset!==null||snapshot.next_offset!==null;
      if(nav.hidden){$('output-previous').disabled=true;$('output-next').disabled=true;$('output-position').textContent='';return;}
      nav.setAttribute('aria-label',copy('Çıktılar arasında gezin','Browse outputs'));
      $('output-position').textContent=(position+1)+'/'+sequence.length;
      $('output-position').setAttribute('aria-label',(displayLabel(getState().selected,getState().selectedHash)||copy('Çıktı','Output'))+' · '+(position+1)+copy(' / ',' of ')+sequence.length);
      for(const [name,step,label] of [['output-previous',-1,copy('Önceki çıktı','Previous output')],['output-next',1,copy('Sonraki çıktı','Next output')]]){
        const button=$(name),target=adjacentOutput(step),node=nodes.get(target?.index),within=position+step>=0&&position+step<sequence.length;
        button.textContent=step<0?'← '+label:label+' →';button.setAttribute('aria-label',label);
        button.disabled=!target||!node?.ready||node.button.disabled||!slotCurrent(target.index,node.stamp,node);
        button.setAttribute('title',!within?label:!target?copy('Bu çıktı başka bir sayfada. Çıktı listesinden sayfa değiştir.','This output is on another page. Change pages in the output list.'):button.disabled?copy('Bu çıktı henüz görüntülenemiyor. Mevcut görünüm korunur.','This output cannot be displayed yet. Your current view is preserved.'):label);
      }
    }
    async function moveOutput(step,button){
      const target=adjacentOutput(step);if(!target||button.disabled)return;
      const start=getState(),identity=bound,focused=document.activeElement===button,hash=snapshot.artifacts.find(a=>a.id===target.artifact_id)?.sha256;
      try{await openSlot(target.index);}catch(_){return;}
      const view=getState();
      const focusTarget=button.disabled?$(step>0?'output-previous':'output-next'):button;
      if(focused&&!focusTarget.disabled&&bound===identity&&view.enabled&&view.project===start.project&&view.selected===target.artifact_id&&view.selectedHash===hash&&['access','visibility','edit'].every(k=>view[k]===start[k])&&document.hasFocus?.()!==false&&(document.activeElement===button||document.activeElement===document.body))focusTarget.focus?.({preventScroll:true});
    }
    function render(){
      if(!snapshot||blocked){renderOutputNavigation();return;}
      const view=getState(),isDisplayed=slot=>slot.artifact_id===view.selected&&view.selectedPreviewAvailable===true;
      if(!view.enabled){for(const node of nodes.values())node.button.disabled=true;renderOutputNavigation();return;}
      const visible=visibleSlots(),waiting=visible.filter(slot=>slot.status==='awaiting_capture').length;
      $('pending-workspace').hidden=!snapshot.slots.length&&snapshot.previous_offset===null&&snapshot.next_offset===null;
      $('pending-title').textContent=copy('Çıktılar','Outputs');
      $('pending-summary').textContent=waiting?copy('Panele eklenmesi beklenen görsel: ','Images awaiting capture: ')+waiting:snapshot.previous_offset!==null||snapshot.next_offset!==null?(offset+1)+'–'+(offset+snapshot.slots.length)+' / '+bound.output_count:'';
      $('pending-status').textContent=copy('Gösterilen çıktı yuvaları: ','Output slots shown: ')+(offset+1)+'–'+(offset+snapshot.slots.length)+' / '+bound.output_count+copy('. Beklemek, üretimin başladığını doğrulamaz.','. Waiting does not confirm generation has started.');
      const active=new Set(snapshot.slots.map(s=>s.index));
      for(const [index,node] of nodes){if(!active.has(index)){node.button.remove();nodes.delete(index);}}
      for(const slot of snapshot.slots){
        let node=nodes.get(slot.index);
        if(!node){const button=document.createElement('button'),image=document.createElement('img'),label=document.createElement('span'),status=document.createElement('span');button.type='button';button.className='pending-card';image.hidden=true;button.append(image,label,status);node={button,image,label,status,stamp:null};nodes.set(slot.index,node);$('pending-cards').append(button);button.addEventListener('click',()=>openSlot(slot.index));}
        const artifact=snapshot.artifacts.find(a=>a.id===slot.artifact_id),preview=verified.get(slot.artifact_id),live=preview&&previewLive(artifact);
        node.button.hidden=false;node.button.setAttribute('data-artifact-id',slot.artifact_id||'');
        const outputLabel=artifact?displayLabel(artifact.id,artifact.sha256):copy('Çıktı ','Output ')+(slot.index+1);
        node.label.textContent=outputLabel;node.button.setAttribute('aria-label',outputLabel);node.image.alt=outputLabel;
        if(!visible.includes(slot)){node.button.hidden=true;node.button.disabled=true;continue;}
        node.button.setAttribute('aria-pressed',String(isDisplayed(slot)));
        node.button.disabled=true;
        if(!live){node.stamp=null;node.image.removeAttribute('src');node.image.hidden=true;node.status.hidden=false;node.status.textContent=slot.status==='awaiting_capture'?copy('Panele aktarılması bekleniyor','Awaiting capture'):slot.status==='unavailable'?copy('Bu çıktıya erişim doğrulanamıyor','Output access is unavailable'):copy('Kayıt var; önizleme kullanılamıyor','Registered; preview unavailable');continue;}
        const guards=getState(),stamp=JSON.stringify([epoch,guards.access,guards.navigation,guards.visibility,guards.edit,artifact.id,artifact.sha256,artifact.project_revision,preview.preview.sha256,artifact.preview_retention??null,artifact.preview_expires_at]);
        if(node.stamp===stamp){node.button.disabled=!node.ready;continue;}
        node.stamp=stamp;node.guards=guards;node.ready=false;node.image.hidden=true;node.status.hidden=false;node.status.textContent=copy('Doğrulanmış önizleme yükleniyor','Loading verified preview');
        node.image.onload=()=>{if(!slotCurrent(slot.index,stamp,node))return;if(node.image.naturalWidth>0&&node.image.naturalHeight>0){node.ready=true;node.image.hidden=false;node.button.disabled=false;node.status.textContent='';node.status.hidden=true;renderOutputNavigation();}};
        node.image.onerror=()=>{if(!slotCurrent(slot.index,stamp,node))return;node.ready=false;node.image.hidden=true;node.button.disabled=true;node.status.hidden=false;node.status.textContent=copy('Önizleme gösterilemedi','Preview could not be displayed');renderOutputNavigation();};
        node.image.src=preview.preview.data_url;
      }
      renderOutputNavigation();notifyGallery();
      $('pending-previous').hidden=snapshot.previous_offset===null;$('pending-next').hidden=snapshot.next_offset===null;
      if(expiryTimer!==null)clearTimeout(expiryTimer);expiryTimer=null;
      const deadlines=snapshot.artifacts.filter(a=>previewLive(a)).map(a=>a.preview_expires_at).filter(Number.isFinite);
      if(deadlines.length)expiryTimer=setTimeout(()=>{expiryTimer=null;render();},Math.min(2147483647,Math.max(1,Math.min(...deadlines)*1000-Date.now()+1)));
    }
    async function observe(){
      if(!enabled()||flight)return;
      const start=getState(),ticket=epoch,identity=bound,requested=offset,nonce=session+':presentation:'+ ++serial;
      const current=()=>enabled()&&epoch===ticket&&bound===identity&&offset===requested&&['access','navigation','visibility','edit'].every(k=>getState()[k]===start[k]);
      flight=true;
      try{
        const result=await call('get_creative_presentation',{project_id:identity.project_id,presentation_id:identity.presentation_id,request_nonce:nonce,offset:requested});
        if(!current())return;
        const checked=observation(identity,unwrap(result),nonce,requested,known),value=checked.value;
        const bundle=result?._meta?.['idemind/presentationArtwork']||result?.meta?.['idemind/presentationArtwork']||null;
        const anchor=value.artifacts[0]?.id??null,scope={project:value.project,artifacts:value.artifacts,selected_artifact_id:anchor};
        const previews=await validatePreviews(scope,bundle);
        if(!current())return;
        for(const slot of value.slots){const preview=previews.get(slot.artifact_id);if(preview&&preview.preview.sha256!==slot.delivery?.preview?.sha256)reject();}
        known=checked.bindings;snapshot=value;verified=previews;render();
      }catch(error){if(current()){
        if(['access_paused','authentication_required','insufficient_scope','not_found','context_invalidated','provenance_unproven','provenance_ineligible','provenance_excluded','evidence_mismatch','invalid_presentation','invalid_artwork','artifact_bytes_differ'].includes(error?.code)){block();onDenied(error.code);}
        else{$('pending-status').textContent=copy('Güncel çıktı durumu alınamadı. Son doğrulanmış kayıtlar korunuyor.','Current output status could not be read. Previously verified records are retained.');$('pending-summary').textContent=$('pending-status').textContent;}
      }}finally{flight=false;schedule();}
    }
    function page(next){if(!snapshot||flight||next===null)return;++epoch;offset=next;clearPixels();nodes.clear();$('pending-cards').replaceChildren();schedule(0);}
    $('pending-next').addEventListener('click',()=>page(snapshot?.next_offset??null));
    $('pending-previous').addEventListener('click',()=>page(snapshot?.previous_offset??null));
    $('output-previous').addEventListener('click',()=>moveOutput(-1,$('output-previous')));
    $('output-next').addEventListener('click',()=>moveOutput(1,$('output-next')));
    $('rounds-previous').addEventListener('click',()=>readGroups(groupPage?.previous_offset??null));
    $('rounds-next').addEventListener('click',()=>readGroups(groupPage?.next_offset??null));
    $('rounds-refresh').addEventListener('click',()=>readGroups(groupPage?.offset??null));
    $('presentation-groups').addEventListener('change',()=>{if(groupReadActive()||blocked||disposed||!getState().enabled)return;const chosen=groups.find(x=>x.presentation_id===$('presentation-groups').value)||bound?.presentation_id===$('presentation-groups').value&&bound;if(chosen){reset(entry(chosen));groupNotice='';$('pending-workspace').hidden=chosen.output_count===0;renderGroups();schedule(0);}});
    return {sync,wake,block,context,liveTargetToken,followAcceptedTarget,hasOutputGallery,containsArtifact,displayLabel,active:()=>!!bound&&!blocked,dispose(){disposed=true;block();},expire:render};
  }
  const api={entry,observation,roundPage,panelState,displayGroup,create};if(typeof module!=='undefined'&&module.exports)module.exports=api;if(root)root.IdemindPresentation=api;
})(typeof window==='undefined'?null:window);
