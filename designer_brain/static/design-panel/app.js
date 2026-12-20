/* SPDX-License-Identifier: MPL-2.0
 * This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */
(function () {
  'use strict';
  const {PanelController, PanelError, pageLabel, MAX_BUNDLE} = window.IdemindPanel;
  const $ = id => document.getElementById(id);
  const versionLabel=version=>window.IdemindBrain.artifactVersionLabel(version,version?.version);
  const pending = new Map();
  let retired=false, resizeObserver=null, stateQueue=Promise.resolve();
  let initialized = false, host = {}, capabilities = {}, loading = false, expectedProject = null;
  let brainVisible = false, brands = [], projects = [], brandOffset = 0, projectOffset = 0, brainEpoch = 0;
  let previewReady = false, sequence = 0, boundOrigin = null, jobEpoch = 0, inspectionEpoch = 0;
  const session = crypto.randomUUID();
  let activeScope={}, deliveryEpoch=0, refreshing=false, jobRead=null;
  const setupDrafts=new Map(), appInputs=new Map();
  let capabilityEvidence=null;
  let modelContextQueue=Promise.resolve(), modelContextGeneration=0, publishedWorkflow=null;
  let renderedArtifact=null;
  let openedFile=null, resourceRefreshPending=false;
  let handoffSending=false, privateStateAvailable=typeof window.openai?.setWidgetState==='function';
  const historyLimits=new Map();
  let readinessTimer=null;
  let earlyDelivery=null, fileDelivery=null, fileState='none', panelOpenFailure=null, earlyPayloadOrder=0, earlyFailureOverflow=0;
  const earlyPanelFailures=new Map();
  let threadDelivery=null, openedThreadKey=null;
  const cancelledDrafts=new Map();
  const diagnosticFailureMethods=new WeakMap();
  const diagnosticMethods=new Set(['ui/initialize','ui/message','ui/update-model-context','ui/request-display-mode','resources/read','resources/subscribe','resources/unsubscribe',
    'get_project','get_design_context','list_brands','list_projects','get_artifact','get_feedback','list_designer_memories','get_project_source','get_designer_memory','get_design_trace','record_feedback']);
  const diagnosticErrors=new Set(['no_host','no_tools','host_error','timeout','tool_failed','scope_mismatch','invalid_context','invalid_bundle','invalid_receipt','superseded',
    'authentication_required','insufficient_scope','access_paused','not_found','rate_limited','service_unavailable','stale_cursor','persistence_unavailable','context_size_exceeded']);
  const diagnosticState={runtime:/^[0-9]+\.[0-9]+\.[0-9]+$/.test($('panel-diagnostics').dataset.runtime||'')?$('panel-diagnostics').dataset.runtime:'unknown',
    bridge:'not_initialized',server_tools:'unknown',lifecycle:'active',initial_payload:'not_received',last_method:'none',last_failed_method:'none',failure_phase:'none',error_class:'none',rpc_code:null,context_read_status:'not_started',primary_read_failure:null,context_mode:'unknown'};
  function renderDiagnostics(){ $('panel-diagnostic-status').textContent=JSON.stringify(diagnosticState,null,2); }
  function sanitizedFailure(phase,method,error){
    return {failure_phase:['initialization','tool_call','context_read','initial_payload','bridge'].includes(phase)?phase:'bridge',
      last_failed_method:diagnosticMethods.has(method)?method:'other',
      error_class:diagnosticErrors.has(error?.code)?error.code:['TypeError','ReferenceError','SyntaxError'].includes(error?.name)?error.name:'unexpected_error',
      rpc_code:Number.isSafeInteger(error?.rpcCode)?error.rpcCode:null};
  }
  function diagnosticFailure(phase,method,error){
    if(retired)return;
    const failure=sanitizedFailure(phase,method,error);Object.assign(diagnosticState,failure);
    if(phase==='context_read'){diagnosticState.context_read_status='failed';diagnosticState.primary_read_failure=failure;}
    renderDiagnostics();
  }
  renderDiagnostics();
  function deliveryArguments(value) {
    if(!value||typeof value!=='object')return null;
    const project=typeof value.project_id==='string'&&value.project_id.length<=200?value.project_id:null;
    const file=value.file&&typeof value.file.resourceUri==='string'&&value.file.resourceUri.length<=4000
      ?{resourceUri:value.file.resourceUri,...(typeof value.file.name==='string'?{name:value.file.name.slice(0,300)}:{})}:null;
    let artwork=null;
    try{if(value.artwork&&new TextEncoder().encode(JSON.stringify(value.artwork)).length<=MAX_BUNDLE)artwork=value.artwork;}catch(_){}
    if(file&&artwork)return null;
    const revision=Number.isSafeInteger(value.project_revision)&&value.project_revision>0?value.project_revision:null;
    return file||project||artwork?{...(project?{project_id:project}:{}),...(revision?{project_revision:revision}:{}),...(file?{file}:{}),...(artwork?{artwork}:{})}:null;
  }
  function queueDelivery(args,origin,source) {
    args=deliveryArguments(args);if(!args)return;
    // One bounded pending route. A context-only result cannot erase its file.
    if(earlyDelivery?.args.file&&!args.file&&(source==='result'||!earlyDelivery.args.project_id||args.project_id===earlyDelivery.args.project_id))return;
    if(earlyDelivery?.args.file&&args.file?.resourceUri===earlyDelivery.args.file.resourceUri)
      args={...earlyDelivery.args,...args};
    if(earlyDelivery?.args.artwork&&!args.artwork&&!args.file&&source==='result'
      &&(!args.project_id||args.project_id===earlyDelivery.args.project_id))return;
    earlyDelivery={args,origin,source,order:++earlyPayloadOrder};
  }
  function resultArtwork(metadata) {
    // Standard MCP result _meta plus the documented ChatGPT full envelope.
    return metadata?.['idemind/artwork']||metadata?._meta?.['idemind/artwork']
      ||metadata?.mcp_tool_result?._meta?.['idemind/artwork']
      ||metadata?.call_tool_result?._meta?.['idemind/artwork']||null;
  }
  function consumeToolResult(body,metadata,origin) {
    if(body!==undefined&&body!==null&&(diagnosticState.initial_payload==='not_received'||diagnosticState.initial_payload==='unrecognized'||body?.data?.view==='design-panel')){
      diagnosticState.initial_payload=body?.ok===false?'tool_error':body?.ok===true&&body.data?.view==='design-panel'
        ?(body.data.project&&typeof body.data.project.id==='string'?'project_present':'no_project'):'unrecognized';
      renderDiagnostics();
      if(body?.ok===false)diagnosticFailure('initial_payload','other',body.error);
    }
    if(body?.ok===false&&!controller.bundle){
      const error=new PanelError(diagnosticErrors.has(body.error?.code)?body.error.code:'tool_failed','Bağlantı kurulamadı.');
      if(!initialized){
        const failure={error,origin,order:++earlyPayloadOrder};
        if(earlyPanelFailures.has(origin)||earlyPanelFailures.size<4)earlyPanelFailures.set(origin,failure);
        else earlyFailureOverflow=failure.order;
      }
      else {panelOpenFailure=error;$('status').textContent=errorText(error,'read');renderEmpty();}
    }
    if(body?.ok!==true||body.error!=null||body.data?.view!=='design-panel')return;
    const args=deliveryArguments({file:body.data.file,artwork:resultArtwork(metadata)||body.data.artwork,project_id:body.data.project?.id,project_revision:body.data.project?.revision});
    const unscoped=body.data.project===null&&body.data.file==null&&body.data.artwork==null&&resultArtwork(metadata)==null
      &&Array.isArray(body.data.brands)&&body.data.context?.project===null&&body.data.context?.brand===null;
    if(!args&&!unscoped)return;
    // Context-only receipts cannot detach a pending or verified exact-file route.
    if(unscoped&&(earlyDelivery||controller.bundle||fileDelivery||threadDelivery||openedFile))return;
    if(!initialized){
      if(args)queueDelivery(args,origin,'result');
      else earlyDelivery={args:{},unscoped:true,origin,source:'result',order:++earlyPayloadOrder};
      return;
    }
    panelOpenFailure=null;$('status').textContent='';
    (args?input(args,'result'):loadJob({})).catch(error=>{$('status').textContent=errorText(error);renderEmpty();});
  }
  function renderEmpty() {
    if(controller.bundle){$('empty').hidden=true;return;}
    $('panel').setAttribute('data-displayed-artifact-id','');$('panel').setAttribute('data-displayed-artifact-sha256','');
    $('empty').hidden=brainVisible;
    const project=contextController.context?.project,latest=contextController.context?.decision_context?.latest_artifact;
    $('empty-artifact').hidden=!latest;
    $('empty-artifact').textContent=latest?`Son kayıt: ${latest.name||'Kaydedilmiş sürüm'}`:'';
    let state='unbound',title=project?'Bu iş aynı sohbetten sürer.':'Tasarım aynı sohbetten sürer.';
    let detail='Gerçek çıktı hazır olduğunda önizlemesi bu işe bağlanır.';
    if(loading){state='loading';title='Güncel tasarım açılıyor…';detail='Kaydedilmiş dosya ve sürümü doğrulanıyor.';}
    else if(panelOpenFailure){state='opening_failed';title='Bu tasarım görünümü açılamadı.';detail=errorText(panelOpenFailure,'read');}
    else if(fileState==='unsupported'){state='host_file_unavailable';title='Önizleme bağlantısı bu görünümde okunamadı.';detail='Tasarım aynı sohbetteki önizleme ve özgün dosya bağlantılarından erişilebilir. Yeni bir tasarım yüklemen gerekmez.';}
    else if(fileState==='failed'){state='file_unavailable';title='Güncel önizleme açılamadı.';detail='Aynı sohbetteki gerçek çıktı bağlantıları korunur. Bağlantı yeniden hazırlanmalı; eski bir tasarım güncel sayılmaz.';}
    else if(latest){state='registered_without_preview';title='Son sürüm kayıtlı.';detail='Önizlemesi bu görünüme henüz bağlanmadı. Güncel tasarım aynı sohbetteki dosya bağlantısından erişilebilir.';}
    else if(project){state='no_artifact';title='Bu iş için henüz kayıtlı tasarım yok.';detail='Brief ve yaratıcı çalışma aynı sohbetten devam eder. İlk gerçek çıktı burada gösterilebilir.';}
    $('empty-title').textContent=title;$('empty-detail').textContent=detail;
    $('empty').setAttribute('data-state',state);
  }
  function stopFileSubscription() {
    const previous=openedFile;openedFile=null;resourceRefreshPending=false;
    if(previous)request('resources/unsubscribe',{uri:previous.file.resourceUri},5000).catch(()=>{});
  }
  async function refreshOpenedFile() {
    if(!openedFile)return;
    if(controller.busy||loading){resourceRefreshPending=true;return;}
    resourceRefreshPending=false;
    const current=openedFile,delivery=++deliveryEpoch;
    fileDelivery={resourceUri:current.file.resourceUri,project_id:current.project_id,delivery};
    loading=true;setBusy();
    try{await readFile(current.file,current.project_id,delivery);}
    catch(error){if(current===openedFile)$('status').textContent=errorText(error);}
    finally{if(fileDelivery?.delivery===delivery)fileDelivery=null;if(delivery===deliveryEpoch){loading=false;setBusy();}if(resourceRefreshPending&&!controller.busy&&!loading)refreshOpenedFile();}
  }
  const scopeKey=scope=>JSON.stringify([scope.brand_id||null,scope.project_id||null]);
  function post(message, teardownAck=false) { if(retired&&!teardownAck)return; window.parent.postMessage({jsonrpc: '2.0', ...message}, boundOrigin && boundOrigin !== 'null' ? boundOrigin : '*'); }
  function request(method, params, timeout = 45000) {
    if(retired)return Promise.reject(new PanelError('superseded','Bu görünüm kapandı.'));
    if (window.parent === window) return Promise.reject(new PanelError('no_host', 'Paneli desteklenen sohbet uygulamasından açın.'));
    const diagnosticMethod=method==='tools/call'?params?.name:method;
    diagnosticState.last_method=diagnosticMethods.has(diagnosticMethod)?diagnosticMethod:'other';renderDiagnostics();
    return new Promise((resolve, reject) => {
      const id = `idemind-${session}-${++sequence}`;
      const timer = setTimeout(() => { pending.delete(id); reject(new PanelError('timeout', 'Yanıt alınamadı. Notunuz taslakta duruyor; aynı notu yeniden deneyebilirsiniz.')); }, timeout);
      pending.set(id, {resolve, reject, timer});
      post({id, method, params});
    }).catch(error=>{diagnosticFailure(method==='ui/initialize'?'initialization':method==='tools/call'?'tool_call':'bridge',diagnosticMethod,error);throw error;});
  }
  const controller = new PanelController((name, args) => {
    if (!capabilities.serverTools) {const error=new PanelError('no_tools', 'Bu görünümde kayıt bağlantısı yok. Aynı sohbetten devam edebilirsiniz.');diagnosticFailure('tool_call',name,error);throw error;}
    return request('tools/call', {name, arguments: args});
  });
  const callWithLifecycle=controller.call.bind(controller);
  controller.call=async(name,args)=>{try{return await callWithLifecycle(name,args);}catch(error){
    if(error!==null&&(typeof error==='object'||typeof error==='function'))diagnosticFailureMethods.set(error,diagnosticMethods.has(name)?name:'other');
    diagnosticFailure('tool_call',name,error);throw error;}};
  const contextController = new window.IdemindBrain.ContextController((name,args)=>controller.call(name,args), renderContext);
  function paragraph(text,className='hint') {const p=document.createElement('p');p.className=className;p.textContent=text;return p;}
  function renderContext(context) {
    $('job-context').hidden=false;
    $('context-summary').replaceChildren();$('workflow-summary').replaceChildren();
    const project=context.project, brief=context.current_brief, latest=context.decision_context?.latest_artifact;
    $('project-title').textContent=project?.title||context.brand?.name||'Tasarım bağlamı';
    $('context-summary').append(paragraph(project?`${context.brand.name} / ${project.title}`:context.brand?`${context.brand.name} / Marka bağlamı`:'Marka seçilmeden önce kişisel iş akışı','context-title'));
    if(project) {
      $('project-title').textContent=project.title;
      $('context-summary').append(paragraph(`Brief: ${brief?.state||'bilinmiyor'} · Son kayıt: ${latest?.name||'henüz sürüm yok'}`));
    }
    for(const rule of (context.workflow_memories||[]).slice(0,3)) {
      const p=document.createElement('div');p.className='workflow-rule';p.textContent=(rule.inspection_only?'İnceleme · ':'')+rule.statement;p.append(paragraph(rule.applies_when));if(rule.inspection_only)p.append(paragraph('Envanter kaydıdır; bu host ve aşama için uygulanabilirliği doğrulanmadı.'));if(rule.workflow_scope_review_required)p.append(paragraph('İş akışı kapsamı ayrıca incelenmeli.'));$('workflow-summary').append(p);
    }
    if(!context.workflow_memories?.length) $('workflow-summary').append(paragraph('Etkin iş akışı tercihi bu bağlamda görünmüyor.'));
    else if(context.workflow_memories.length>3) $('workflow-summary').append(paragraph(`${context.workflow_memories.length-3} diğer iş akışı tercihi haritada.`));
    const count=context.coverage?.total_project_sources;
    $('reference-status').textContent=project?`${count??'Bilinmeyen sayıda'} kayıtlı kaynak · Yerel font ve varlık dosyaları bu görünümde kontrol edilmedi.`:'Güncel istek tercihlerin önündedir. Bu hafıza araç erişimi izni vermez.';
    showGraph();
    renderEmpty();
  }
  function clearContext() {
    contextController.epoch++; contextController.context=null; inspectionEpoch++;
    ++modelContextGeneration;
    publishModelContext(true).catch(()=>{});
    for(const id of ['graph','graph-records','graph-legend','record-detail','context-summary','workflow-summary','selected-sources']) $(id).replaceChildren();
    $('record-detail').append(paragraph('Güncel kapsamdan bir kayıt seç.'));
    $('reference-status').textContent='';$('graph-count').textContent='';
  }
  function renderSources() {
    const target=$('selected-sources');target.replaceChildren();
    const data=controller.bundle?.source_context;
    if(!data){target.append(paragraph('Bu iş için seçili kaynak metadatası hazırlanmadı. Kaynakları aynı sohbette seçebilirsin.'));return;}
    for(const source of data.sources) {
      const item=document.createElement('div');item.className='source-row';
      item.append(paragraph(source.label,'context-title'),paragraph(source.reference),paragraph(`Durum: ${source.state} · ${source.pending_review?'Güncel sürüm inceleme bekliyor':'Yeni inceleme kaydı yok'}`));
      if(source.saved_file_only)item.append(paragraph('Kaydedilmiş dosya bilgisi. Uygulamadaki kaydedilmemiş değişiklikler bilinmiyor.'));
      target.append(item);
    }
    target.append(paragraph('Bu paket gözlem anını gösterir. Yeniden açarken erişimi ve kaynak sürümünü kontrol et. Sürekli izleme etkin değil.'));
  }
  function setupChoice() {
    return window.IdemindSetup.choices({apps:Array.from(appInputs).filter(([,input])=>input.checked).map(([id])=>id),other_app:$('other-app-name').value,source:$('source-choice').value,workflow:$('workflow-choice').value});
  }
  function restoreSetupDrafts(value) {
    for(const entry of Array.isArray(value?.setup_drafts)?value.setup_drafts.slice(-20):[]) {
      if(!Array.isArray(entry)||entry.length!==2||typeof entry[0]!=='string'||entry[0].length>500)continue;
      try{const ids=JSON.parse(entry[0]);if(!Array.isArray(ids)||ids.length!==2||ids.some(id=>id!==null&&(typeof id!=='string'||id.length>200)))continue;
        setupDrafts.set(JSON.stringify(ids),window.IdemindSetup.choices(entry[1]));}catch(_){}
    }
  }
  function applySetupDraft() {
    const choice=setupDrafts.get(scopeKey(activeScope))||window.IdemindSetup.choices();
    for(const [id,input] of appInputs)input.checked=choice.apps.includes(id);
    $('other-app-name').value=choice.other_app||'';$('source-choice').value=choice.source;$('workflow-choice').value=choice.workflow;
    updateSetupSummary();renderCapabilityFacts();
  }
  function updateSetupSummary() {
    $('other-app-name').disabled=!appInputs.get('other')?.checked;
    const choice=setupChoice(),names=choice.apps.map(id=>id==='other'&&choice.other_app?choice.other_app:window.IdemindSetup.registry.find(app=>app.id===id).name);
    const sources={none:'Kaynak henüz seçilmedi',local_file:'Yerel dosya',drive_file:'Drive dosyası',mail:'Seçili e-posta',other:'Diğer seçili kaynak'};
    const title=contextController.context?.project?.title||contextController.context?.brand?.name||'Henüz doğrulanmamış çalışma kapsamı';
    $('workflow-summary-copy').value=`Çalışma: ${title}\nUygulamalar: ${names.join(', ')||'Henüz seçilmedi'}\nKaynak: ${sources[choice.source]}\nÇalışma şekli: ${choice.workflow==='on_demand'?'İstediğimde kontrol et':'Seçili değişiklikleri incele'}\nBunlar tercihlerdir; erişim izni, kaynak seçimi veya tasarım onayı değildir. Bağlantı ve sürekli izleme etkinleştirilmedi.`;
    $('setup-status').textContent='Seçimler bu çalışma kapsamına ait bir taslak. Hazır olduğunda aynı sohbete aktarabilirsin.';
  }
  function renderCapabilityFacts() {
    const matches=capabilityEvidence&&scopeKey(capabilityEvidence.scope||{})===scopeKey(activeScope);
    for(const app of window.IdemindSetup.registry) {
      const facts=window.IdemindSetup.capability(app.id,matches?capabilityEvidence.apps?.[app.id]||{}:{});
      const yesNo=value=>value===null?'bilinmiyor':value?'evet':'hayır';
      $('capability-'+app.id).textContent=`Bildirilen durum · Algılama: ${yesNo(facts.detected)} · İzin: ${yesNo(facts.authorized)} · Bağlantı: ${yesNo(facts.connected)} · Test: ${yesNo(facts.tested)} · Güncellik eski: ${yesNo(facts.stale)}${facts.checked_at?' · Kontrol: '+facts.checked_at:''}`;
    }
  }
  function renderSetup() {
    const actionText='Bu tercih için mevcut araçlar, dosya gereksinimleri ve izinler sohbette doğrulanır; seçim bağlantı kurmaz.';
    for(const app of window.IdemindSetup.registry) {
      const item=document.createElement('label');item.className='app-choice';
      const input=document.createElement('input');input.type='checkbox';input.value=app.id;input.name='creative-app';appInputs.set(app.id,input);
      const content=document.createElement('span');content.append(paragraph(app.name,'context-title'),paragraph(actionText));
      const details=document.createElement('details'),summary=document.createElement('summary');summary.textContent='Bağlantı durumu';
      const facts=paragraph('','capability-facts');facts.id='capability-'+app.id;details.append(summary,facts);content.append(details);
      // Keep a direct reference; the test harness also resolves these IDs.
      item.append(input,content);$('app-choices').append(item);
    }
    $('setup-view').addEventListener('change',()=>{setupDrafts.set(scopeKey(activeScope),setupChoice());updateSetupSummary();remember();});
    $('continue-workflow').addEventListener('click',async()=>{
      const epoch=jobEpoch,choices=setupChoice(),scope={...activeScope};
      setupDrafts.set(scopeKey(scope),choices);remember();
      if(!capabilities.updateModelContext||legacyContextMode()==='unsupported'){$('setup-status').textContent='Bu görünüm sohbet aktarımını desteklemiyor. Aşağıdaki özeti kopyalayıp aynı sohbete yapıştırabilirsin.';return;}
      publishedWorkflow={scope,choices,text:$('workflow-summary-copy').value};
      try{const sent=await publishModelContext();
        if(sent&&epoch===jobEpoch)$('setup-status').textContent='Seçim özeti aynı sohbetin bağlamına aktarıldı. Erişim ve kaynak seçimi sohbette doğrulanmalı.';
      }catch(error){if(epoch===jobEpoch)$('setup-status').textContent='Aktarım doğrulanamadı. Özeti kopyalayıp aynı sohbete yapıştırabilirsin.';}
    });
    applySetupDraft();renderSources();
  }
  async function loadJob(target=activeScope,receiptRevision=null) {
    if(controller.busy)throw new PanelError('busy','Not kaydı sürüyor; ardından kapsamı değiştirin.');
    target=typeof target==='string'?{project_id:target}:{...target};
    const samePreview=controller.bundle&&target.project_id===controller.bundle.project_id&&(!target.brand_id||target.brand_id===controller.bundle.brand_id);
    const sameScope=target.project_id?target.project_id===activeScope.project_id&&(!target.brand_id||target.brand_id===activeScope.brand_id)
      :!activeScope.project_id&&target.brand_id===activeScope.brand_id;
    if(!sameScope)publishedWorkflow=null;
    diagnosticState.context_read_status='reading';diagnosticState.primary_read_failure=null;renderDiagnostics();
    const openingFailureAtReadStart=panelOpenFailure;
    const epoch=++jobEpoch;brainEpoch++;if(!sameScope)clearContext();capabilityEvidence=null;
    const read=jobRead={epoch,project_id:target.project_id||null,revision:0,receiptRevision:receiptRevision||0,pendingRevision:0,pending:true,success:false};
    activeScope={...(target.brand_id?{brand_id:target.brand_id}:{}),...(target.project_id?{project_id:target.project_id}:{})};expectedProject=activeScope.project_id||null;
    if(samePreview)controller.project=null;else controller.clear();
    projects=[];projectOffset=0;picker('project-picker',[],null);picker('brand-picker',brands,activeScope.brand_id);
    applySetupDraft();render();refreshing=true;setBusy();$('brain-status').textContent='Güncel bağlam okunuyor…';
    let readMethod=activeScope.project_id?'get_project':'get_design_context';
    try {
      if(activeScope.project_id) {
        const project=await controller.call('get_project',{project_id:activeScope.project_id});
        if(epoch!==jobEpoch)return;
        if(project?.id!==activeScope.project_id||(activeScope.brand_id&&project.brand_id!==activeScope.brand_id))throw new PanelError('scope_mismatch','Proje kapsamı uyuşmuyor.');
        read.revision=Number.isSafeInteger(project.revision)?project.revision:0;
        activeScope={brand_id:project.brand_id,project_id:project.id};applySetupDraft();
        if(samePreview)await controller.refresh(project);
        if(epoch!==jobEpoch)return;
      }
      readMethod='get_design_context';
      await contextController.load(activeScope);
      if(epoch!==jobEpoch)return;
      const revision=contextController.context?.project?.revision;
      if(Number.isSafeInteger(revision))read.revision=Math.max(read.revision,revision);
      picker('brand-picker',brands,activeScope.brand_id);
      if(brainVisible&&activeScope.brand_id){readMethod='list_projects';await loadProjects(activeScope.brand_id);}
      if(epoch!==jobEpoch)return;
      if(panelOpenFailure===openingFailureAtReadStart){panelOpenFailure=null;if(openingFailureAtReadStart)$('status').textContent='';}
      read.success=true;diagnosticState.context_read_status='succeeded';diagnosticState.primary_read_failure=null;renderDiagnostics();$('brain-status').textContent='';render();renderSources();updateSetupSummary();contextSelection();
    }catch(error){
      if(error.code==='superseded'||epoch!==jobEpoch)return;
      diagnosticFailure('context_read',diagnosticFailureMethods.get(error)||readMethod,error);
      clearContext();controller.project=null;render();
      $('brain-status').textContent=errorText(error,'read');$('reference-status').textContent='Bağlam okunamadı; bu durum boş hafıza anlamına gelmez.';$('job-context').hidden=false;
    }finally{if(epoch===jobEpoch){read.pending=false;refreshing=false;setBusy();
      // A newer receipt arriving behind an older in-flight snapshot gets one
      // fresh read. The follow-up carries the receipt, never an endless retry.
      if(read.success&&read.pendingRevision>read.revision)await loadJob(activeScope,read.pendingRevision);
    }}
  }
  function navigateScope(target) {
    if(controller.busy){$('brain-status').textContent='Not kaydı sürüyor; ardından kapsamı değiştirin.';return;}
    ++deliveryEpoch;loading=false;
    return loadJob(target);
  }
  function switchView(brain) {
    brainVisible=brain;$('brain-view').hidden=!brain;$('artwork').hidden=brain||!controller.bundle;renderEmpty();
    if(brain)$('work-details').open=true;
    $('brain-tab').setAttribute('aria-pressed',String(brain));$('work-tab').setAttribute('aria-pressed',String(!brain));
    if(brain&&!brands.length) loadBrands().catch(error=>{$('brain-status').textContent=errorText(error,'read');});
    showGraph();
  }
  function picker(id,records,selected) {
    const select=$(id), first=document.createElement('option');first.value='';first.textContent=id==='brand-picker'?'Marka seç':'Proje seç';select.replaceChildren(first);
    for(const record of records) {const o=document.createElement('option');o.value=record.id;o.textContent=record.name||record.title;select.append(o);}
    select.value=selected||'';
  }
  async function loadBrands(more=false) {
    const page=await controller.call('list_brands',{limit:100,offset:more?brandOffset:0});
    brands=more?[...brands,...page]:page;brandOffset=brands.length;$('more-brands').hidden=page.length<100;
    const activeBrand=contextController.context?.brand?.id;
    picker('brand-picker',brands,activeBrand);showGraph();
    if(!more&&activeBrand)await loadProjects(activeBrand);
  }
  async function loadProjects(brandId,more=false) {
    const epoch=++brainEpoch,scopeEpoch=jobEpoch;
    const page=await controller.call('list_projects',{brand_id:brandId,limit:100,offset:more?projectOffset:0});
    if(epoch!==brainEpoch||scopeEpoch!==jobEpoch||activeScope.brand_id!==brandId)return;
    if(page.some(p=>p.brand_id!==brandId))throw new PanelError('scope_mismatch','Marka kapsamı değişti.');
    projects=more?[...projects,...page]:page;projectOffset=projects.length;$('more-projects').hidden=page.length<100;
    picker('project-picker',projects,contextController.context?.project?.id);showGraph();
  }
  const nodeColors={brand:'#d92c25',project:'#313c4e',workflow:'#946fc1',memory:'#b18544',artifact:'#498c79',feedback:'#678ba7',source:'#9a778b',trace:'#60738b'};
  const relations={belongs_to:'Markaya ait proje',registered_version:'Kayıtlı tasarım sürümü',feedback:'Kayıtlı geri bildirim',feedback_on:'Notun bağlı olduğu sürüm',registered_source:'Seçili kaynak kaydı',active_rule:'Etkin kural',derived_from:'Kuralın kanıtı',brief_reference:'Seçili brief referansı',latest_registered:'Son kayıtlı sürüm',selection_event:'Karar kaydı',selected_artifact:'Kaydedilmiş final seçimi',decision_evidence:'Kararın kanıtı'};
  function showGraph() {
    if(!brainVisible||!contextController.context)return;
    let graph;
    try{graph=window.IdemindBrain.buildGraph(contextController.context);}catch(error){$('brain-status').textContent=errorText(error,'read');return;}
    for(const id of ['graph','graph-records','graph-legend','brand-navigation'])$(id).replaceChildren();
    for(const brand of brands.filter(b=>b.id!==activeScope.brand_id)) {
      const button=document.createElement('button');button.textContent='Marka · '+brand.name;button.addEventListener('click',()=>navigateScope({brand_id:brand.id}));$('brand-navigation').append(button);
    }
    const query=$('record-search').value.toLocaleLowerCase(),matching=graph.nodes.filter(n=>(n.label+' '+n.id+' '+graph.labels[n.type]).toLocaleLowerCase().includes(query));
    const visible=matching.slice(0,100),keys=new Set(visible.map(n=>n.key)),edges=graph.edges.filter(e=>keys.has(e.from)&&keys.has(e.to)),nodes=new Map(visible.map(n=>[n.key,n]));
    $('graph-count').textContent=`Bu kesitte ${graph.nodes.length} kayıt · ${graph.edges.length} kanıtlı bağ`;
    const partial=matching.length>100||graph.coverage.more_memories||graph.coverage.more_workflow_memories||graph.coverage.more_designer_memories||graph.coverage.more_artifacts||graph.coverage.more_feedback||graph.coverage.more_historical_sources;
    const coverageWarning='Bu görünüm sınırlı bir kesit. Görünmeyen kayıtlar yok sayılmaz.';
    if(partial)$('brain-status').textContent=coverageWarning;
    else if($('brain-status').textContent===coverageWarning)$('brain-status').textContent='';
    if(!visible.length){$('graph').append(paragraph(query?'Bu kapsamda aramanla eşleşen kayıt yok.':'Bu bağlamda görüntülenecek etkin kayıt yok. Aday tercihler bu görünümde gösterilmez.'));return;}
    const nodeButton=node=>{const button=document.createElement('button');button.className='relation-node';button.style.setProperty('--node-color',nodeColors[node.type]);button.textContent=`${graph.labels[node.type]} · ${node.label}`;button.addEventListener('click',()=>inspectNode(node,graph));return button;};
    for(const edge of edges){
      const row=document.createElement('div');row.className='relation-row';
      const relation=document.createElement('div');relation.className='relation-label';relation.append(paragraph(relations[edge.relation]||edge.relation));
      const evidence=document.createElement('details'),summary=document.createElement('summary');summary.textContent='Kanıt kaydı';evidence.append(summary,paragraph(edge.basis,'record-id'));relation.append(evidence);
      row.append(nodeButton(nodes.get(edge.from)),relation,nodeButton(nodes.get(edge.to)));$('graph').append(row);
    }
    const connected=new Set(edges.flatMap(e=>[e.from,e.to]));
    for(const node of visible.filter(n=>!connected.has(n.key))){const row=document.createElement('div');row.className='unlinked-record';row.append(nodeButton(node),paragraph('Bu kayıt için doğrulanmış bağ yok.'));$('graph').append(row);}
    for(const node of visible)$('graph-records').append(nodeButton(node));
  }
  async function inspectNode(node,graph) {
    if(node.type==='brand'){await navigateScope({brand_id:node.id});return;}
    if(node.type==='project'){await navigateScope({brand_id:node.record.brand_id,project_id:node.id});return;}
    const epoch=contextController.epoch,inspection=++inspectionEpoch,detail=$('record-detail');detail.replaceChildren();
    const title=document.createElement('h3');title.textContent=node.label;detail.append(paragraph(graph.labels[node.type],'eyebrow'),title,paragraph(node.id,'record-id'));
    const facts=document.createElement('pre');facts.textContent=JSON.stringify(node.record,null,2);detail.append(facts);
    for(const edge of graph.edges.filter(e=>e.from===node.key||e.to===node.key))detail.append(paragraph(`${relations[edge.relation]||edge.relation} · Kanıt kaydı: ${edge.basis}`));
    detail.append(paragraph('Düzeltmek için bu kayıt kimliğini aynı sohbette belirt. Bu görünüm kendiliğinden bir kararı veya tercihi değiştirmez.'));
    const methods={artifact:['get_artifact','artifact_id'],feedback:['get_feedback','feedback_id'],source:['get_project_source','source_id'],trace:['get_design_trace','trace_id']};
    if(node.type==='workflow'||(node.type==='memory'&&node.record.category)){detail.append(paragraph('Etkin kişisel tercihin genel ifadesi ve uygulama koşulu gösterilir. Aday tercihler bu görünümde yer almaz. Kaynak müşterinin metni otomatik alınmaz. Bu görünüm, güncel host veya iş için uygulanabilirlik onayı değildir.'));if(node.record.inspection_only)detail.append(paragraph('Bu kayıt yalnız envanter incelemesidir.'));if(node.record.workflow_scope_review_required)detail.append(paragraph('İş akışı kapsamı ayrıca incelenmeli.'));return;}
    const method=methods[node.type];if(!method)return;
    if(node.record.project_id&&node.record.project_id!==activeScope.project_id){detail.append(paragraph('Kanıt başka bir projeye bağlı; kaynak metni burada alınmaz.'));return;}
    try{
      const record=await controller.call(method[0],{[method[1]]:node.id});
      if(epoch!==contextController.epoch||inspection!==inspectionEpoch)return;
      if(record?.id!==node.id||record.brand_id!==activeScope.brand_id||(record.project_id&&record.project_id!==activeScope.project_id))throw new PanelError('scope_mismatch','Kayıt kapsamı uyuşmuyor.');
      facts.textContent=JSON.stringify(record,null,2);
      const url=window.IdemindSetup.safeUrl(record.uri||record.reference_uri);
      if(url){const link=document.createElement('a');link.href=url;link.target='_blank';link.rel='noopener noreferrer';link.textContent='Doğrulanacak kaynak bağlantısı';detail.append(link);}
      if(['deleted','forgotten','invalidated'].includes(record.status))detail.append(paragraph('Bu kayıt artık etkin kanıt değildir. Eski içerik geri getirilmez.'));
    }catch(error){if(epoch===contextController.epoch&&inspection===inspectionEpoch)detail.append(paragraph('Ayrıntı okunamadı: '+errorText(error,'read')));}
  }
  function remember(required=false) {
    if(retired)return required?Promise.reject(new PanelError('superseded','Bu görünüm kapandı.')):Promise.resolve();
    const state={modelContent:null,privateContent:{...controller.state(),setup_drafts:Array.from(setupDrafts).slice(-20)}};
    // Serialize writes so an older pending snapshot cannot overwrite the send barrier.
    const write=stateQueue.then(async()=>{
      if(retired)throw new PanelError('superseded','Bu görünüm kapandı.');
      if(typeof window.openai?.setWidgetState!=='function')throw new PanelError('persistence_unavailable','Aktarım durumu korunamadı.');
      await window.openai.setWidgetState(state);
    });
    stateQueue=write.catch(()=>{});
    const result=write.catch(error=>{privateStateAvailable=false;if(!retired)draftStatus();if(required)throw error;});
    draftStatus();return result;
  }
  function teardown(id) {
    if(!retired) {
      diagnosticState.lifecycle='retired';renderDiagnostics();
      retired=true;controller.dispose();++deliveryEpoch;++jobEpoch;++brainEpoch;++inspectionEpoch;++modelContextGeneration;
      contextController.epoch++;earlyDelivery=null;fileDelivery=null;threadDelivery=null;
      openedFile=null;resourceRefreshPending=false;
      clearTimeout(readinessTimer);resizeObserver?.disconnect();
      for(const entry of pending.values()){clearTimeout(entry.timer);entry.reject(new PanelError('superseded','Bu görünüm kapandı.'));}
      pending.clear();
    }
    post({id,result:{}},true);
  }
  function draftStatus() {
    $('draft-status').textContent=controller.bundle&&controller.draft().text.trim()&&!controller.draft().receipt
      ?privateStateAvailable?'Taslak bu sürüm ve sayfaya bağlıdır. Geri yükleme bu uygulamanın özel durum desteğine bağlıdır.'
        :'Taslak bu açık görünümde duruyor. Kapatmadan önce notu kaydet veya aynı sohbete kopyala.'
      :'';
  }
  function errorText(error, operation='write') {
    if(operation==='read') {
      const readErrors={
        authentication_required:'Bağlamı okumak için Idemind hesabını yeniden bağlayın.',
        insufficient_scope:'Bu kaydı okumak için erişim izni gerekiyor.',
        access_paused:'Idemind erişimi duraklatılmış. Hesap ayarlarından devam edebilirsiniz.',
        not_found:'Bu kayıt bağlı hesapta bulunamadı. Doğru projeyi sohbetten yeniden açın.',
        rate_limited:'Bağlamı okumak için kısa süre sonra yeniden deneyin.',
        service_unavailable:'Bağlam bağlantısı şu anda kullanılamıyor. Yenile ile yeniden deneyin.',
        timeout:'Bağlam yanıtı alınamadı. Yenile ile yeniden deneyin.',
        stale_cursor:'Kayıt sayfaları tutarlı okunamadı. Yenile ile yeniden deneyin.',
      };
      return readErrors[error?.code] || 'İstenen kayıt okunamadı. Aynı sohbetten devam edebilirsiniz.';
    }
    const known = {
      authentication_required: 'Not kaydetmek için Idemind hesabını yeniden bağlayın.',
      insufficient_scope: 'Not kaydetmek için Idemind yazma izni gerekiyor.',
      access_paused: 'Idemind erişimi duraklatılmış. Hesap ayarlarından devam edebilirsiniz.',
      not_found: 'Bu tasarım bağlı hesapta bulunamadı. Doğru projeyi sohbetten yeniden açın.',
      revision_conflict: 'Proje değişti. Notunuz korundu; yeniden kaydetmeyi deneyin.',
      rate_limited: 'Kısa süre sonra aynı notu yeniden deneyin.',
      service_unavailable: 'Kayıt sonucu henüz doğrulanamadı. Aynı notu yeniden deneyin.',
    };
    return known[error?.code] || (error instanceof PanelError ? error.message : 'İşlem tamamlanamadı. Aynı sohbetten devam edebilirsiniz.');
  }
  function setBusy() {
    const busy = retired || loading || controller.busy;
    $('panel').setAttribute('aria-busy', String(busy));
    $('note').disabled = busy;
    $('bundle-file').disabled = busy;
    $('brand-picker').disabled = busy;$('project-picker').disabled = busy;
    $('refresh-context').disabled=busy;
    for(const id of ['brand-navigation','graph','graph-records'])for(const button of $(id).querySelectorAll('button'))button.disabled=busy;
    for (const button of $('versions').querySelectorAll('button')) button.disabled = busy;
    $('page-picker').disabled=busy;
    $('page-prev').disabled=busy||controller.pageNumber()===1;
    $('page-next').disabled=busy||controller.pageNumber()>=(controller.version()?.page_count||1);
    $('save').disabled = busy || refreshing || !controller.project || !controller.bundle || !capabilities.serverTools || !previewReady || !controller.draft().text.trim();
    $('save').textContent = controller.busy&&!handoffSending ? 'Kaydediliyor…' : 'Notu kaydet';
    const draft=controller.bundle?controller.draft():null;
    $('request-revision').disabled=busy||refreshing||!controller.project||!previewReady||!draft?.text.trim()
      ||['transferred','uncertain'].includes(draft?.handoff?.state);
    $('request-revision').textContent=handoffSending?'Sohbete aktarılıyor…':'Bu istekle sohbette devam et';
    const sent=['sending','transferred','uncertain'].includes(draft?.handoff?.state);
    $('cancel-draft').disabled=busy||refreshing||sent||!controller.bundle||(!draft?.text.trim()&&!cancelledDrafts.has(controller.key()));
    $('cancel-draft').textContent=cancelledDrafts.has(controller.key())&&!draft?.text.trim()?'Taslağı geri getir':'Taslağı iptal et';
    for(const id of ['compare-toggle','compare-version','compare-linked','compare-mode'])$(id).disabled=busy||!controller.comparisonVersion();
    $('compare-page').disabled=busy||!controller.comparisonVersion()||controller.comparison.linked;
    for(const button of $('alternatives').querySelectorAll('button'))button.disabled=busy;
  }
  function applyHost(context) {
    host = {...host, ...context};
    const priorView=context['openai/modelContext']?.structuredContent?.panel_view;
    if(priorView)controller.restoreViews({views:[priorView]});
    if(['light','dark'].includes(host.theme))document.documentElement.setAttribute('data-theme',host.theme);
    if(context.idemindCapabilities){capabilityEvidence=context.idemindCapabilities;renderCapabilityFacts();}
    if (context.styles?.variables) {
      for (const [key, value] of Object.entries(context.styles.variables)) {
        if (/^--[a-z0-9-]+$/.test(key) && typeof value === 'string' && !/url\s*\(/i.test(value)) document.documentElement.style.setProperty(key, value);
      }
    }
    document.body.dataset.mode = host.displayMode === 'fullscreen' ? 'fullscreen' : 'inline';
    $('expand').hidden = host.displayMode === 'fullscreen' || !host.availableDisplayModes?.includes('fullscreen');
  }
  function modelContextSnapshot(clear) {
    if(clear)return {content:[],structuredContent:{}};
    const scope={...activeScope}, candidate=controller.displayedContext();
    const displayed=candidate&&candidate.project_id===scope.project_id&&candidate.brand_id===scope.brand_id?candidate:null;
    const workflow=publishedWorkflow&&scopeKey(publishedWorkflow.scope)===scopeKey(scope)?publishedWorkflow:null;
    const content=[];
    if(workflow)content.push({type:'text',text:workflow.text});
    if(displayed){
      const label=versionLabel(controller.version())+(controller.version()?.pages?` · ${pageLabel(controller.version())} ${displayed.displayed_page_number}`:'');
      content.push({type:'text',text:`Idemind panelinde görüntülenen tasarım: ${label}. Bu gezinme final seçimi veya revizyon talebi değildir.\n`+JSON.stringify(displayed)});
    }
    // Preserve existing selection/panel_view and choices fields for consumers.
    // The scope binds both parts, and null removes a formerly present part.
    return {content,structuredContent:{kind:'idemind.panel-context',scope,
      choices:workflow?.choices||null,displayed_selection:displayed,...(displayed||{})}};
  }
  function legacyContextMode(){
    const value=capabilities.updateModelContext,isModality=v=>v!==null&&typeof v==='object'&&!Array.isArray(v);
    if(value===false||value?.text===false&&value?.structuredContent===false)return 'unsupported';
    const text=isModality(value?.text),structured=isModality(value?.structuredContent);
    return text&&structured?'both':structured?'structured':text?'text':'unknown';
  }
  function legacyContextParams(snapshot,mode){
    const params=mode==='structured'?{structuredContent:{...snapshot.structuredContent,text_content:snapshot.content}}:
      mode==='text'?{content:[{type:'text',text:JSON.stringify(snapshot)}]}:snapshot;
    if(new TextEncoder().encode(JSON.stringify(params)).length>24000)throw new PanelError('context_size_exceeded','Panel bağlamı aktarım sınırını aşıyor.');
    return params;
  }
  function publishModelContext(clear=false) {
    const mode=legacyContextMode();diagnosticState.context_mode=mode;if(!retired)renderDiagnostics();
    // Missing declaration remains unknown. Preserve the legacy no-publish path
    // for absent capability; explicit supported modalities select exact fields.
    if(retired||!initialized||capabilities.updateModelContext==null||mode==='unsupported')return Promise.resolve(false);
    const generation=modelContextGeneration,scope=scopeKey(activeScope),key=controller.key(),snapshot=modelContextSnapshot(clear);
    // One writer for full replacement snapshots, including explicit clearing.
    // In-flight calls finish before newer ones; stale queued snapshots are skipped.
    const task=modelContextQueue.then(async()=>{
      if(generation!==modelContextGeneration||(!clear&&(scope!==scopeKey(activeScope)||key!==controller.key())))return false;
      try{
        const result=await request('ui/update-model-context',legacyContextParams(snapshot,mode));
        if(!result||typeof result!=='object'||Array.isArray(result)||result.isError===true||'isError' in result&&typeof result.isError!=='boolean')throw new PanelError('host_error','Panel bağlamı güncellemesi doğrulanamadı.');
      }
      catch(error){
        diagnosticFailure('bridge','ui/update-model-context',error);
        if(generation===modelContextGeneration&&(clear||scope===scopeKey(activeScope)))
          $('revision-context-status').textContent='Panel bağlamının güncellenmesi doğrulanamadı. Sohbette güncel işi ve sürümü açıkça belirtin.';
        throw error;
      }
      return true;
    });
    modelContextQueue=task.catch(()=>{});
    return task;
  }
  function contextSelection() {
    const context=controller.displayedContext(),generation=modelContextGeneration;
    if (!context) {
      $('revision-context-status').textContent='';
      publishModelContext().catch(()=>{});
      return;
    }
    const label=versionLabel(controller.version())+(controller.version()?.pages?` · ${pageLabel(controller.version())} ${context.displayed_page_number}`:'');
    const fallback=`Görüntülenen sürüm sohbete aktarılamadı. Revizyon isterken ${label}’yi belirtin.`;
    if (!capabilities.updateModelContext||legacyContextMode()==='unsupported') { $('revision-context-status').textContent=fallback; return; }
    const key=controller.key();
    publishModelContext().then(sent=>{
      if(sent&&generation===modelContextGeneration&&key===controller.key())$('revision-context-status').textContent='';
    }).catch(()=>{if(generation===modelContextGeneration&&key===controller.key())$('revision-context-status').textContent=fallback;});
  }
  function render() {
    const v = controller.version(), bundle = controller.bundle;
    if (!v) { $('artwork').hidden = true;renderEmpty();$('work-summary').textContent='Aynı sohbetten devam et.';$('project-title').textContent=contextController.context?.project?.title||contextController.context?.brand?.name||'Tasarım';renderSources();setBusy();return; }
    $('empty').hidden = true; $('artwork').hidden = brainVisible;
    $('panel').setAttribute('data-displayed-artifact-id',v.artifact_id);$('panel').setAttribute('data-displayed-artifact-sha256',v.sha256);
    $('project-title').textContent = controller.project?.title || bundle.title;
    const label = versionLabel(v);
    const format=v.uri.split('/').at(-1).split('.').at(-1).toUpperCase();
    const unit=pageLabel(v);
    $('work-summary').textContent=label+(/^[A-Z0-9]{1,8}$/.test(format)?' · '+format:'')+(v.pages?` · ${unit} ${controller.pageNumber()} / ${v.page_count}`:' · Çalışma sürümü');
    $('version-label').textContent = label;
    $('note-version').textContent = label + (v.pages?` · ${unit} ${controller.pageNumber()}`:'') + ' için';
    $('versions').replaceChildren();
    for (const version of bundle.versions) {
      const button = document.createElement('button');
      button.textContent = versionLabel(version);
      button.setAttribute('aria-pressed', String(version.artifact_id === controller.selected));
      button.addEventListener('click', () => { controller.select(version.artifact_id); render();remember(); contextSelection(); });
      $('versions').append(button);
    }
    $('page-navigation').hidden=!v.pages;
    $('page-unit').textContent=unit;
    $('page-picker').replaceChildren();
    for(let n=1;n<=(v.page_count||1);n++){const option=document.createElement('option');option.value=String(n);option.textContent=String(n);$('page-picker').append(option);}
    $('page-picker').value=String(controller.pageNumber());$('page-count').textContent='/ '+(v.page_count||1);
    const preview=controller.pagePreview();
    if($('main-image').src!==preview.data_url)previewReady=false;
    $('main-image').onload = () => { previewReady = true;zoomPreview(); setBusy(); };
    $('compare-image').onload=zoomPreview;
    $('main-image').onerror = () => { previewReady = false; $('status').textContent = 'Önizleme açılamadı. Tasarımı sohbetten yeniden açın.'; setBusy(); };
    $('main-image').alt = `${v.name} · ${label}`+(v.pages?` · ${unit} ${controller.pageNumber()} / ${v.page_count}`:'');
    $('main-image').src = preview.data_url;
    const other = controller.comparisonVersion(controller.comparison.artifact_id)||controller.comparisonVersion();
    controller.comparison.artifact_id=other?.artifact_id||null;
    $('compare-version').replaceChildren();
    for(const version of bundle.versions.filter(item=>item.artifact_id!==v.artifact_id)) {
      const option=document.createElement('option');option.value=version.artifact_id;
      option.textContent=versionLabel(version);$('compare-version').append(option);
    }
    $('compare-version').value=other?.artifact_id||'';
    $('compare-toggle').checked=controller.comparison.enabled&&!!other;
    $('compare-mode').value=controller.comparison.mode;
    $('compare-linked').checked=controller.comparison.linked;
    $('compare-toggle').disabled = !other;
    if (!other) $('compare-toggle').checked = false;
    compare();
    const selection = controller.project?.decision_context?.selection;
    const finalId = selection?.state === 'selected' ? selection.artifact?.id : null;
    $('selection-status').textContent = finalId === v.artifact_id ? 'Bu sürüm kayıtlı final seçimi.' : finalId ? 'Görüntülenen sürüm, kayıtlı finalden farklı.' : 'Henüz kayıtlı bir final seçimi yok.';
    if(!controller.project)$('selection-status').textContent='Karar durumu bu okumada doğrulanamadı. Yenile ile yeniden dene.';
    else if(['reopened','invalidated'].includes(selection?.state))$('selection-status').textContent=selection.state==='reopened'?'Final kararı yeniden açıldı; etkin final seçimi yok.':'Önceki final kararı geçersiz; etkin final seçimi yok.';
    const latest=controller.project?.decision_context?.latest_artifact;
    if(latest&&latest.id!==v.artifact_id)$('selection-status').textContent+=' Daha yeni kayıt: '+(latest.name||bundle.versions.find(item=>item.artifact_id===latest.id)?.name||'Yeni sürüm')+'. Bu önizleme önceki sürüme ait.';
    $('selection-status').hidden=!!controller.project&&!finalId&&!['reopened','invalidated'].includes(selection?.state)&&(!latest||latest.id===v.artifact_id);
    const draft = controller.draft();
    $('note').value = draft.text;
    $('count').textContent = `${Array.from(draft.text).length} / 2000`;
    $('save-status').textContent = draft.receipt ? (draft.receipt.view_ref?`Not ${unit.toLocaleLowerCase()} ${draft.receipt.view_ref.page_number} için kaydedildi.`:'Not bu sürüme kaydedildi.') : '';
    $('revision-status').textContent=draft.handoff?.state==='transferred'?'İstek aynı sohbete aktarıldı. Yeni dosya sonucu sohbette görünür.':draft.handoff?.state==='uncertain'?'Aktarım sonucu belirsiz. Aynı sohbeti kontrol et; isteği yeniden göndermeden önce mevcut sonucu gör.':'';
    $('revision-copy').hidden=true;
    const original=window.IdemindSetup.safeUrl(v.uri);
    $('original-link').hidden=!original;if(original)$('original-link').href=original;
    renderAlternatives();renderReadiness();draftStatus();
    renderHistory();
    setBusy();
  }
  function renderHistory() {
    $('history').replaceChildren();
    $('more-notes').hidden=true;$('history-coverage').textContent='';
    if(!controller.project){$('history').append(paragraph('Notlar bu okumada doğrulanamadı.'));return;}
    const all=(controller.project.feedback||[]).filter(note=>controller.feedbackMatches(note));
    const limit=historyLimits.get(controller.key())||3,notes=all.slice(0,limit);
    if (!notes.length) {
      const p = document.createElement('p'); p.className = 'hint'; p.textContent = 'Gösterilecek yorum yok.'; $('history').append(p);
    }
    for (const note of notes) {
      const p = document.createElement('p'); p.className = 'saved-note'; p.textContent = note.text;
      if(controller.version()?.pages)p.append(paragraph(note.view_ref?`${pageLabel(controller.version())} ${note.view_ref.page_number}`:'Belgenin tamamı için not'));
      $('history').append(p);
    }
    $('more-notes').hidden=all.length<=limit;
    if(controller.project.coverage?.has_more?.feedback)$('history-coverage').textContent='Sunucudan son yorumların sınırlı bir kesiti okundu. Bu görünümde önceden kaydedilmiş notlar kimlikleriyle yeniden doğrulanır.';
    if(controller.feedbackReadFailures)$('history-coverage').textContent+=' Önceki bazı notlar yeniden doğrulanamadı; bu, silindikleri anlamına gelmez.';
  }
  function renderAlternatives() {
    const target=$('alternatives');target.replaceChildren();
    const groups=controller.bundle?.interaction_context?.alternative_groups||[];target.hidden=!groups.length;
    for(const group of groups){
      const row=document.createElement('div');row.append(paragraph(group.label||'Hazırlanmış alternatifler','context-title'));
      for(const id of group.artifact_ids){const version=controller.bundle.versions.find(v=>v.artifact_id===id),button=document.createElement('button');
        button.textContent=version.name;button.setAttribute('aria-pressed',String(id===controller.selected));
        button.addEventListener('click',()=>{controller.select(id);render();remember();contextSelection();});row.append(button);}
      target.append(row);
    }
  }
  function renderReadiness() {
    clearTimeout(readinessTimer);readinessTimer=null;
    const data=controller.bundle?.work_context,target=$('work-readiness');target.hidden=!data;
    if(!data)return;
    const master=data.current_master,known=controller.bundle.versions.find(v=>v.artifact_id===master.artifact_id&&v.sha256===master.sha256);
    $('master-status').textContent=master.state==='unselected'?'Güncel ana dosya henüz seçilmedi.':master.state!=='available'?'Güncel ana dosya bu kontrolde okunamadı.':master.pending_analysis?'Kaydedilmiş ana dosya değişti; bu önizleme ve önceki kontroller yenilenmeli.':known?`Güncel ana dosya: ${versionLabel(known)}${known.artifact_id!==controller.selected?' · Görüntülenen sürüm farklı.':''}`:master.changed_since_selection?'Ana dosyanın kaydedilmiş değişikliği incelendi. Güncel ana dosya bu sürüm penceresinde yer almıyor.':'Güncel ana dosya bu sürüm penceresinde yer almıyor.';
    const fresh=Date.now()<=Date.parse(data.expires_at)&&Date.now()>=Date.parse(data.checked_at)-30000;
    if(fresh){readinessTimer=setTimeout(renderReadiness,Math.max(1,Date.parse(data.expires_at)-Date.now()+1));readinessTimer?.unref?.();}
    $('readiness-status').textContent=!controller.project?'Çalışma kapsamı bu okumada doğrulanamadı. Aynı sohbette yeniden kontrol et.':!fresh?'Teslim kontrolü güncelliğini yitirdi. Aynı sohbette yeniden kontrol et.':data.evidence==='boundary_only'?'Ana dosya kontrol edildi; teslim ve içerik incelemesi henüz doğrulanmadı.':data.delivery_ready?'Kontrol anında gerekli teslim dosyaları ve bu dosyalara bağlı incelemeler tam.':data.preparation_ready?'Çalışma hazır; teslim için aşağıdaki adımlar bekliyor.':'Çalışmaya devam etmeden önce aşağıdaki adımlar gerekiyor.';
    const names={select_current_master:'Güncel ana dosyayı seç',verify_current_master:'Ana dosyayı doğrula',analyze_saved_master_change:'Kaydedilmiş ana dosya değişikliğini incele',confirm_source_scope:'Kaynak erişimini bu iş için doğrula',authorize_source:'Seçili kaynak erişimini doğrula',verify_capability:'Çalışma bağlantısını doğrula',verify_source_access:'Seçili kaynağı kontrol et',restore_source_access:'Seçili kaynak erişimini yeniden kur',assign_delivery:'İstenen teslim dosyasını tamamla',register_delivery:'Teslim dosyasını kaydet',technical_review:'Dosyanın teknik kontrolünü tamamla',visual_review:'Görsel incelemeyi tamamla',content_review:'İçerik ve kaynak karşılaştırmasını tamamla',human_approval:'İstenen insan onayını al'};
    Object.assign(names,{refresh_delivery_plan:'Güncel brief için teslim planını yenile',authorize_selected_source:'Seçili kaynağın bu iş için erişimini doğrula',verify_selected_source:'Seçili kaynağı güncel olarak kontrol et',restore_selected_source_access:'Seçili kaynağa erişimi yeniden kur',restore_current_master:'Güncel ana dosyaya erişimi yeniden kur',preserve_current_master_snapshot:'Ana dosyanın mevcut sürümünü koru',produce_required_deliverable:'İstenen teslim dosyasını üret',restore_deliverable:'Teslim dosyasına erişimi yeniden kur',register_changed_deliverable:'Değişen teslim dosyasını yeni sürüm olarak kaydet',revalidate_deliverable_for_brief:'Teslim dosyasını güncel brief ile karşılaştır',reconcile_deliverable_with_master:'Teslim dosyasını güncel ana dosya ile karşılaştır',produce_required_variant:'İstenen dil, biçim veya ölçüdeki dosyayı tamamla',review_deliverable:'Teslim dosyasının bekleyen teknik, görsel ve içerik incelemelerini tamamla',wait_for_held_work:'Bekletilen iş için yeni yönlendirmeyi bekle',bring_host_online:'Çalışma bağlantısını yeniden aç',validate_workspace_compatibility:'Bağlantıyı seçili çalışma klasöründe doğrula',prepare_delivery_plan:'Bu işin teslim planını hazırla'});
    $('readiness-steps').replaceChildren();
    for(const row of data.deliverables)$('readiness-steps').append(paragraph(`${row.label}: ${row.status==='held'?'bekletiliyor':row.state==='ready'?'kontrol anında tam':'kontrol bekliyor'}`));
    for(const step of data.next_steps)$('readiness-steps').append(paragraph(names[step.code]||'Bu teslim için bekleyen kontrolü aynı sohbette tamamla.'));
    $('readiness-steps').append(paragraph('Kaydedilmiş dosya kontrolüdür. Uygulamadaki kaydedilmemiş değişiklikler ve yaratıcı insan onayı bu kontrolden çıkarılmaz.'));
  }
  function compare() {
    const other=controller.comparisonVersion($('compare-version').value);
    const number=controller.comparison.linked?controller.pageNumber():controller.comparison.page_number;
    const preview=other?controller.pagePreview(other,number):null;
    const visible = $('compare-toggle').checked && !!preview;
    if(preview){$('compare-image').src=preview.data_url;$('compare-image').alt=`${other.name} · ${versionLabel(other)} · ${pageLabel(other)} ${number}`;}
    $('compare-page').replaceChildren();
    for(let n=1;n<=(other?.page_count||1);n++){const option=document.createElement('option');option.value=String(n);option.textContent=pageLabel(other)+' '+n;$('compare-page').append(option);}
    $('compare-page').value=String(number);$('compare-page-label').hidden=!other?.pages;
    $('compare-linked-label').hidden=!other?.pages&&!controller.version()?.pages;
    $('compare-page').disabled=controller.comparison.linked;
    $('compare-page-status').textContent=$('compare-toggle').checked&&other&&!preview?`Karşı sürümde ${number}. sayfa yok.`:$('compare-toggle').checked&&other?.pages&&controller.comparison.linked?'Birlikte gezinme fiziksel sırayı eşler; içerik sayfalarının eşitliğini doğrulamaz.':'';
    $('compare-version-label').hidden=!$('compare-toggle').checked||!other;
    $('comparison-controls').hidden=!$('compare-toggle').checked;
    $('stage').setAttribute('data-comparison',visible&&controller.comparison.mode==='side_by_side'?'side_by_side':'overlay');
    $('comparison').hidden = !visible; $('slider-label').hidden = !visible||controller.comparison.mode==='side_by_side';
    $('comparison').style.clipPath = controller.comparison.mode==='side_by_side'?'none':`inset(0 ${100 - Number($('compare-slider').value)}% 0 0)`;
    zoomPreview();
  }
  function zoomPreview() {
    const value=$('preview-zoom').value||'fit',fit=value==='fit',factor=value==='2'?2:1;
    $('stage').setAttribute('data-zoom',fit?'fit':'raster');
    for(const id of ['main-image','compare-image']){
      const image=$(id);image.style.width=fit?'100%':Math.max(1,image.naturalWidth||1)*factor+'px';
      image.style.maxHeight=fit?'':'none';
    }
  }
  async function loadBundle(text, routedProject=null, delivery=deliveryEpoch) {
    if(delivery!==deliveryEpoch)return;
    loading = true; previewReady = false; $('artwork').hidden = true; setBusy();
    $('status').textContent = 'Tasarım sürümleri doğrulanıyor…';
    try {
      // Check project routing before any bundle-driven tool call.
      const parsed = typeof text === 'string' ? JSON.parse(text) : text;
      if (routedProject && parsed?.project_id !== routedProject) throw new PanelError('scope_mismatch', 'Bu dosya açılan projeye ait değil.');
      if(delivery!==deliveryEpoch)return;
      await controller.load(text);
      if(delivery!==deliveryEpoch)return;
      await loadJob({brand_id:controller.bundle.brand_id,project_id:controller.bundle.project_id});
      fileState='bound';$('status').textContent = '';
      render(); renderSources(); contextSelection();
    } catch (error) { if(delivery===deliveryEpoch){fileState='failed';$('status').textContent=errorText(error);renderEmpty();} }
    finally { if(delivery===deliveryEpoch){loading=false;renderEmpty();setBusy();} }
  }
  async function readFile(file, routedProject, delivery) {
    if (!capabilities.experimental?.['openai/resource']) {
      fileState='unsupported';$('status').textContent = 'Host bu görünümde dosya bağlantısını okumayı desteklemiyor.';
      renderEmpty();return;
    }
    const result = await request('resources/read', {uri: file.resourceUri, _meta: {'openai/resource': {representation: 'text'}}});
    if(delivery!==deliveryEpoch)return;
    const item = result?.contents?.find(c => c.uri === file.resourceUri);
    if (!item || (typeof item.text !== 'string' && typeof item.blob !== 'string')) throw new PanelError('invalid_bundle', 'Tasarım dosyası okunamadı.');
    if ((item.text || item.blob).length > MAX_BUNDLE * 1.4) throw new PanelError('invalid_bundle', 'Tasarım paketi çok büyük.');
    const text = typeof item.text === 'string' ? item.text : new TextDecoder('utf-8', {fatal: true}).decode(Uint8Array.from(atob(item.blob), c => c.charCodeAt(0)));
    await loadBundle(text,routedProject,delivery);
  }
  async function input(args,source='input') {
    args=deliveryArguments(args);if(!args)return;
    const newerContextReceipt=!args.file&&!args.artwork&&args.project_revision
      &&args.project_revision>Math.max(jobRead?.epoch===jobEpoch?jobRead.revision:0,controller.project?.revision||0);
    // Tool input and its result describe one opening. Context receipts must not
    // supersede the host file read, even when they arrive before it completes.
    if(fileDelivery&&(!args.project_id||!fileDelivery.project_id||args.project_id===fileDelivery.project_id)) {
      if(!args.file||args.file.resourceUri===fileDelivery.resourceUri)return;
    }
    if(source==='result'&&!newerContextReceipt&&openedFile&&(!args.project_id||args.project_id===openedFile.project_id)
      &&(!args.file||args.file.resourceUri===openedFile.file.resourceUri))return;
    if(source==='result'&&!args.file&&fileDelivery)return;
    if((threadDelivery||openedThreadKey)&&source==='result'&&!newerContextReceipt&&!args.file&&!args.artwork
      &&(!args.project_id||args.project_id===controller.bundle?.project_id||args.project_id===threadDelivery?.project_id))return;
    if(!args.file&&!args.artwork&&args.project_id===activeScope.project_id&&jobRead?.epoch===jobEpoch&&jobRead.project_id===args.project_id){
      const revision=args.project_revision||0;
      if(!jobRead.pending&&!jobRead.success&&!jobRead.revision&&!jobRead.receiptRevision){jobRead.receiptRevision=revision;return;}
      if(revision<=Math.max(jobRead.revision,jobRead.receiptRevision,jobRead.pendingRevision))return;
      if(jobRead.pending){jobRead.pendingRevision=revision;return;}
    }
    if(controller.busy)throw new PanelError('busy','Not kaydı sürüyor; ardından projeyi yeniden açın.');
    const delivery=++deliveryEpoch;
    if(args.artwork){
      const key=JSON.stringify(args.artwork);
      if(key===openedThreadKey&&controller.bundle){render();return;}
      stopFileSubscription();threadDelivery={key,project_id:args.project_id||args.artwork.project_id};
      fileState='pending';loading=true;renderEmpty();setBusy();
      try{
        await loadBundle(args.artwork,args.project_id||null,delivery);
        if(delivery===deliveryEpoch&&controller.bundle)openedThreadKey=key;
      }finally{if(delivery===deliveryEpoch){threadDelivery=null;loading=false;renderEmpty();setBusy();}}
    }else if(args.file){
      openedThreadKey=null;threadDelivery=null;
      stopFileSubscription();
      fileDelivery={resourceUri:args.file.resourceUri,project_id:args.project_id||null,delivery};
      fileState='pending';loading=true;renderEmpty();setBusy();
      try{controller.clear();++jobEpoch;clearContext();activeScope=args.project_id?{project_id:args.project_id}:{};expectedProject=args.project_id||null;render();
        // Formal file input has no project ID. Read its host resource first;
        // bundle validation establishes scope before any project-driven lookup.
        await readFile(args.file,args.project_id||null,delivery);
        if(delivery===deliveryEpoch&&controller.bundle){
          openedFile={file:args.file,project_id:controller.bundle.project_id};
          request('resources/subscribe',{uri:args.file.resourceUri},5000).catch(()=>{});
        }
      }catch(error){if(delivery===deliveryEpoch){fileState='failed';throw error;}}
      finally{if(fileDelivery?.delivery===delivery)fileDelivery=null;if(delivery===deliveryEpoch){loading=false;renderEmpty();setBusy();}}
    }else {if(openedFile&&openedFile.project_id!==args.project_id)stopFileSubscription();if(controller.bundle?.project_id!==args.project_id)openedThreadKey=null;fileState='none';await loadJob({project_id:args.project_id,...(activeScope.project_id===args.project_id&&activeScope.brand_id?{brand_id:activeScope.brand_id}:{})},args.project_revision);}
  }
  window.addEventListener('message', event => {
    if(retired)return;
    if (event.source !== window.parent || (boundOrigin && event.origin !== boundOrigin)) return;
    const message = event.data;
    if (!message || message.jsonrpc !== '2.0') return;
    if (pending.has(message.id)) {
      const entry = pending.get(message.id); pending.delete(message.id); clearTimeout(entry.timer);
      if (!boundOrigin) boundOrigin = event.origin;
      if (message.error) {const error=new PanelError('host_error', 'İşlem uygulama tarafından tamamlanamadı. Notunuz taslakta duruyor.');if(Number.isSafeInteger(message.error.code))error.rpcCode=message.error.code;entry.reject(error);}
      else entry.resolve(message.result);
      return;
    }
    if(message.method==='ui/resource-teardown'&&message.id!==undefined){teardown(message.id);return;}
    if (!initialized) {
      if(message.method==='ui/notifications/tool-input')queueDelivery(message.params?.arguments,event.origin,'input');
      if(message.method==='ui/notifications/tool-result'){
        consumeToolResult(message.params?.structuredContent,message.params,event.origin);
      }
      return;
    }
    if(message.method==='notifications/resources/updated'&&message.params?.uri===openedFile?.file.resourceUri)refreshOpenedFile();
    if (message.method === 'ui/notifications/host-context-changed') applyHost(message.params || {});
    if (message.method === 'ui/notifications/tool-input') input(message.params?.arguments).catch(error => { $('status').textContent = errorText(error);renderEmpty(); });
    if (message.method === 'ui/notifications/tool-result') {
      consumeToolResult(message.params?.structuredContent,message.params,event.origin);
    }
  });
  $('expand').addEventListener('click', async () => {
    try {
      const result = await request('ui/request-display-mode', {mode: 'fullscreen'});
      applyHost({displayMode: result.mode});
      if (result.mode !== 'fullscreen') $('status').textContent = 'Panel bu görünümde genişletilemedi.';
    } catch (error) { $('status').textContent = errorText(error); }
  });
  $('brain-tab').addEventListener('click',()=>switchView(true));$('work-tab').addEventListener('click',()=>switchView(false));
  restoreSetupDrafts(window.openai?.widgetState?.privateContent||window.openai?.widgetState);
  renderSetup();
  $('record-search').addEventListener('input',showGraph);
  $('refresh-context').addEventListener('click',()=>navigateScope(activeScope));
  $('more-brands').addEventListener('click',()=>loadBrands(true).catch(error=>{$('brain-status').textContent=errorText(error,'read');}));
  $('more-projects').addEventListener('click',()=>loadProjects(contextController.context?.brand?.id,true).catch(error=>{$('brain-status').textContent=errorText(error,'read');}));
  $('brand-picker').addEventListener('change',()=>{const id=$('brand-picker').value;if(id)return navigateScope({brand_id:id});});
  $('project-picker').addEventListener('change',()=>{const id=$('project-picker').value;if(id)return navigateScope({brand_id:activeScope.brand_id,project_id:id});});
  $('bundle-file').addEventListener('change', async event => {
    const file = event.target.files[0];
    if (!file) return;
    if (file.size > MAX_BUNDLE) { $('status').textContent = 'Tasarım paketi çok büyük.'; return; }
    stopFileSubscription();const delivery=++deliveryEpoch;await loadBundle(await file.text(),null,delivery);
  });
  $('note').addEventListener('input', () => {
    controller.setText($('note').value); remember();
    $('count').textContent = `${Array.from($('note').value).length} / 2000`;
    $('save-status').textContent = '';$('revision-status').textContent='';$('revision-copy').hidden=true; setBusy();
  });
  $('cancel-draft').addEventListener('click',()=>{
    const draft=controller.draft(),key=controller.key();
    if(!draft||controller.busy||['sending','transferred','uncertain'].includes(draft.handoff?.state))return;
    if(draft.text.trim()){cancelledDrafts.set(key,draft.text);controller.setText('');}
    else if(cancelledDrafts.has(key)){controller.setText(cancelledDrafts.get(key));cancelledDrafts.delete(key);}
    render();remember();setBusy();
    $('revision-status').textContent='Taslak değiştirildi. Dosya, kaydedilmiş not ve aktarılmış istek değişmedi.';
  });
  $('save').addEventListener('click', async () => {
    const version = controller.version();
    try {
      const promise = controller.save(); remember(); setBusy();
      $('save-status').textContent = 'Not kaydediliyor…';
      const receipt=await promise;
      $('save-status').textContent = `Not ${versionLabel(version)}`+(receipt.view_ref?` · Sayfa ${receipt.view_ref.page_number}`:' sürümüne')+' kaydedildi.';
      renderHistory();
    } catch (error) { $('save-status').textContent = errorText(error); }
    finally { remember(); setBusy(); if(resourceRefreshPending)refreshOpenedFile(); }
  });
  function revisionFallback(message) {
    $('revision-copy-text').value=message.content.filter(row=>row.type==='text').map(row=>row.text).join('\n\n');
    $('revision-copy').hidden=false;
  }
  $('request-revision').addEventListener('click',async()=>{
    if(retired||controller.busy)return;
    const key=controller.key();
    let message;
    try {message=controller.revisionMessage(controller.draft().text);}
    catch(error){$('revision-status').textContent=errorText(error);return;}
    if(!capabilities.message?.text){
      revisionFallback(message);$('revision-status').textContent='Bu görünüm doğrudan mesaj aktarımını desteklemiyor. İsteği kopyalayıp aynı sohbete yapıştır; revizyon henüz başlamadı.';return;
    }
    handoffSending=true;
    try {
      const promise=controller.handoffRevision(params=>request('ui/message',params),()=>remember(true));setBusy();remember();
      const receipt=await promise;
      if(!retired&&key===controller.key())$('revision-status').textContent='İstek aynı sohbete aktarıldı. Yeni dosya sonucu sohbette görünür.';
      if(receipt.feedback_saved||receipt.revision_completed)throw new PanelError('invalid_receipt','Aktarım sonucu beklenmeyen bir işlem bildiriyor.');
    }catch(error){
      if(!retired&&key===controller.key()){
        revisionFallback(message);
        $('revision-status').textContent=['sending','uncertain'].includes(controller.draft().handoff?.state)?'Aktarım sonucu belirsiz. Aynı sohbeti kontrol et; otomatik tekrar gönderilmedi.':'Sohbet aktarımı doğrulanamadı. İsteğin korunuyor; aynı sohbete kopyalayabilirsin.';
      }
    }finally{handoffSending=false;remember();setBusy();if(resourceRefreshPending)refreshOpenedFile();}
  });
  $('copy-revision').addEventListener('click',async()=>{
    try{if(typeof window.navigator?.clipboard?.writeText!=='function')throw new Error('clipboard_unavailable');
      await window.navigator.clipboard.writeText($('revision-copy-text').value);$('revision-status').textContent='İstek kopyalandı. Aynı sohbete yapıştır; revizyon henüz başlamadı.';
    }catch(_){$('revision-status').textContent='Aşağıdaki hazır metni seçip aynı sohbete kopyalayabilirsin. Revizyon henüz başlamadı.';}
  });
  function comparisonChange(changes){try{controller.setComparison(changes);compare();remember();setBusy();contextSelection();}catch(error){$('status').textContent=errorText(error);}}
  $('compare-toggle').addEventListener('change',()=>comparisonChange({enabled:$('compare-toggle').checked}));
  function turnPage(number){try{controller.selectPage(number);render();remember();contextSelection();}catch(error){$('status').textContent=errorText(error);}}
  $('page-prev').addEventListener('click',()=>turnPage(controller.pageNumber()-1));
  $('page-next').addEventListener('click',()=>turnPage(controller.pageNumber()+1));
  $('page-picker').addEventListener('change',()=>turnPage(Number($('page-picker').value)));
  $('compare-version').addEventListener('change',()=>comparisonChange({artifact_id:$('compare-version').value,page_number:1}));
  $('compare-page').addEventListener('change',()=>comparisonChange({page_number:Number($('compare-page').value)}));
  $('compare-linked').addEventListener('change',()=>comparisonChange({linked:$('compare-linked').checked}));
  $('compare-mode').addEventListener('change',()=>comparisonChange({mode:$('compare-mode').value}));
  $('compare-slider').addEventListener('input', compare);
  $('preview-zoom').addEventListener('change',zoomPreview);
  $('more-notes').addEventListener('click',()=>{historyLimits.set(controller.key(),(historyLimits.get(controller.key())||3)+10);renderHistory();});
  window.addEventListener('openai:set_globals', event => {
    if(retired)return;
    if (event.detail?.globals?.widgetState && !controller.busy) {
      const value = event.detail.globals.widgetState;
      controller.restore(value.privateContent || value);restoreSetupDrafts(value.privateContent||value);applySetupDraft();
    }
    const globals=event.detail?.globals;
    if(globals&&(globals.toolOutput!==undefined||globals.toolResponseMetadata!==undefined))
      consumeToolResult(globals.toolOutput??window.openai?.toolOutput,globals.toolResponseMetadata??window.openai?.toolResponseMetadata,boundOrigin);
  });
  controller.restore(window.openai?.widgetState?.privateContent || window.openai?.widgetState);
  consumeToolResult(window.openai?.toolOutput,window.openai?.toolResponseMetadata,null);
  request('ui/initialize', {appInfo: {name: 'Idemind Design Panel', version: '1.0.0'},
    appCapabilities: {availableDisplayModes: ['inline', 'fullscreen']}, protocolVersion: '2026-01-26'}, 10000)
    .then(result => {
      if(retired)return;
      capabilities = result.hostCapabilities || {};diagnosticState.bridge='initialized';diagnosticState.server_tools=capabilities.serverTools?'available':'unavailable';renderDiagnostics(); applyHost(result.hostContext || {}); initialized = true;
      post({method: 'ui/notifications/initialized', params: {}});
      $('status').textContent = '';renderEmpty();setBusy();
      if (!capabilities.serverTools) $('status').textContent = 'Bu görünümde kayıt bağlantısı yok. Aynı sohbetten devam edebilirsiniz.';
      const queued=earlyDelivery;
      const failure=[earlyPanelFailures.get(null),earlyPanelFailures.get(boundOrigin),
        ...(earlyFailureOverflow?[{error:new PanelError('tool_failed','Bağlantı kurulamadı.'),origin:boundOrigin,order:earlyFailureOverflow}]:[])]
        .filter(Boolean).sort((a,b)=>b.order-a.order)[0];
      earlyDelivery=null;earlyPanelFailures.clear();earlyFailureOverflow=0;
      // Reconcile bounded early payloads only after the parent origin is bound.
      const trusted=value=>value&&(value.origin===null||value.origin===boundOrigin);
      const route=trusted(queued)?queued:null;
      // A failed opening must not silently become an unrelated projectless read.
      if(trusted(failure)&&(!route||failure.order>route.order)){panelOpenFailure=failure.error;$('status').textContent=errorText(failure.error,'read');renderEmpty();}
      else if(route)(route.unscoped?loadJob({}):input(route.args,route.source)).catch(error=>{$('status').textContent=errorText(error);renderEmpty();});
      else if(capabilities.serverTools&&!fileDelivery)loadJob(activeScope);
      let lastSize = '';
      resizeObserver=new ResizeObserver(() => {
        if (retired||host.displayMode !== 'inline') return;
        const width = Math.ceil(document.body.scrollWidth), height = Math.ceil(document.body.scrollHeight), size = `${width}:${height}`;
        if (size !== lastSize) { lastSize = size; post({method: 'ui/notifications/size-changed', params: {width, height}}); }
      });resizeObserver.observe(document.body);
    }).catch(error => { if(retired)return; diagnosticState.bridge='failed';diagnosticFailure('initialization','ui/initialize',error); $('status').textContent = errorText(error); $('panel').setAttribute('aria-busy', 'false'); });
})();
