/* SPDX-License-Identifier: MPL-2.0
 * This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */
/* Shared, DOM-free panel state. No model calls, credentials, fetch or implicit decisions. */
(function (root) {
  'use strict';
  // Product budget, not a claimed host limit. Native acceptance is checked separately.
  const MAX_BUNDLE = 16 * 1024 * 1024;
  const MAX_VERSIONS = 8;
  const MAX_PAGES = 100;
  class PanelError extends Error {
    constructor(code, message) { super(message); this.code = code; }
  }
  function requireValue(value, message) {
    if (!value) throw new PanelError('invalid_bundle', message);
  }
  function identifier(value) { return typeof value === 'string' && value.length > 0 && value.length <= 200; }
  function hash(value) { return typeof value === 'string' && /^[a-f0-9]{64}$/.test(value); }
  function scopeKey(bundle) { return bundle ? JSON.stringify([bundle.brand_id,bundle.project_id]) : null; }
  function pageLabel(version) { return version?.page_unit==='page'&&/\.pdf$/i.test(version.uri||'')?'PDF sayfası':{page:'Sayfa',frame:'Kare',view:'Görünüm',artboard:'Çalışma yüzeyi'}[version?.page_unit] || 'Sayfa'; }
  function unwrap(result) {
    const object=value=>value!==null&&typeof value==='object'&&!Array.isArray(value);
    const own=(value,key)=>Object.prototype.hasOwnProperty.call(value,key);
    const failure=body=>new PanelError(typeof body?.error?.code==='string'?body.error.code:'tool_failed','İşlem tamamlanamadı. Notunuz taslakta duruyor.');
    if(!object(result))throw failure();
    const bodies=[];
    if(own(result,'ok')){
      // A structured tool-output body, not an arbitrary nested result wrapper.
      if(Object.keys(result).some(key=>!['ok','data','error'].includes(key)))throw failure(result);
      bodies.push(result);
    }else{
      if(own(result,'structuredContent')){
        if(!object(result.structuredContent)||typeof result.structuredContent.ok!=='boolean')throw failure();
        bodies.push(result.structuredContent);
      }
      for(const item of Array.isArray(result.content)?result.content:[]){
        if(item?.type!=='text'||typeof item.text!=='string')continue;
        let parsed;try{parsed=JSON.parse(item.text);}catch(_){continue;}
        if(object(parsed)&&typeof parsed.ok==='boolean')bodies.push(parsed);
      }
    }
    const rejected=bodies.find(body=>Object.keys(body).some(key=>!['ok','data','error'].includes(key))||body.ok!==true||body.error!=null||!own(body,'data'));
    if(result.isError||own(result,'isError')&&typeof result.isError!=='boolean'||!own(result,'ok')&&result.error!=null||rejected||!bodies.length)throw failure(rejected||(!own(result,'ok')&&result.error!=null?result:bodies[0]));
    // A mirrored text envelope may coexist with structuredContent, but a
    // contradictory success must never silently win by transport precedence.
    const ordered=value=>Array.isArray(value)?value.map(ordered):object(value)?Object.fromEntries(Object.keys(value).sort().map(key=>[key,ordered(value[key])])):value;
    let canonical;try{canonical=bodies.map(body=>JSON.stringify(ordered(body.data)));}catch(_){throw failure();}
    if(canonical.some(value=>value!==canonical[0]))throw failure();
    return bodies[0].data;
  }
  // Mirrored with designer_brain.artwork.preview_dimensions: bounded structure, not a pixel
  // decode or fidelity check. Callers bound encoded bytes before this preflight.
  function previewDimensions(bytes,mime){
    const require=condition=>{if(!condition)throw new Error('Unsupported or unsafe passive image structure');};
    const dimensions=(width,height)=>{require(width>0&&width<=20000&&height>0&&height<=20000&&width*height<=20000000);return [width,height];};
    const uint16=at=>bytes[at]*256+bytes[at+1];
    const uint32=at=>bytes[at]*16777216+bytes[at+1]*65536+bytes[at+2]*256+bytes[at+3];
    if(mime==='image/png'){
      require([137,80,78,71,13,10,26,10].every((value,i)=>bytes[i]===value));
      let offset=8,parts=0,size=null,color=null,sawIdat=false,endedIdat=false,sawPalette=false,idatBytes=0;
      while(offset<bytes.length){
        require(++parts<=4096&&bytes.length-offset>=12);
        const length=uint32(offset),kindBytes=bytes.subarray(offset+4,offset+8),kind=String.fromCharCode(...kindBytes),end=offset+12+length,body=offset+8;
        require(end<=bytes.length&&kindBytes.length===4&&Array.from(kindBytes).every(c=>c>=65&&c<=90||c>=97&&c<=122)&&kindBytes[2]>=65&&kindBytes[2]<=90);
        // Passive previews exclude animation and compressed/complex text or color metadata.
        require(!['acTL','fcTL','fdAT','iCCP','zTXt','iTXt'].includes(kind));
        if(parts===1){
          require(kind==='IHDR'&&length===13);
          const width=uint32(body),height=uint32(body+4),depth=bytes[body+8];color=bytes[body+9];
          size=dimensions(width,height);
          require(({0:[1,2,4,8,16],2:[8,16],3:[1,2,4,8],4:[8,16],6:[8,16]}[color]||[]).includes(depth)&&bytes[body+10]===0&&bytes[body+11]===0&&[0,1].includes(bytes[body+12]));
        }else if(kind==='IHDR')require(false);
        else if(kind==='PLTE'){
          require(!sawPalette&&!sawIdat&&length>0&&length<=768&&length%3===0&&![0,4].includes(color));sawPalette=true;
        }else if(kind==='IDAT'){
          require(!endedIdat&&(color!==3||sawPalette));sawIdat=true;idatBytes+=length;
        }else if(kind==='IEND'){
          require(length===0&&end===bytes.length&&sawIdat&&idatBytes>0);return size;
        }else require(kindBytes[0]>=97); // Unknown critical chunks may change decoding semantics.
        if(sawIdat&&kind!=='IDAT')endedIdat=true;
        offset=end;
      }
      require(false);
    }else if(mime==='image/jpeg'){
      require(bytes[0]===255&&bytes[1]===216);
      let offset=2,parts=0,size=null,componentIds=new Set(),sawScan=false;
      while(offset<bytes.length){
        require(++parts<=4096&&bytes[offset]===255);
        while(offset<bytes.length&&bytes[offset]===255)offset++;
        require(offset<bytes.length);
        const marker=bytes[offset++];
        if(marker===0xD9){require(size!==null&&sawScan&&offset===bytes.length);return size;}
        require([0xC0,0xC1,0xC2,0xC4,0xCC,0xDA,0xDB,0xDD,0xFE].includes(marker)||marker>=0xE0&&marker<=0xEF);
        require(offset+2<=bytes.length);
        const length=uint16(offset),end=offset+length,body=offset+2,bodyLength=length-2;
        require(length>=2&&end<=bytes.length);
        if([0xC0,0xC1,0xC2].includes(marker)){
          require(size===null&&bodyLength>=6);
          const precision=bytes[body],height=uint16(body+1),width=uint16(body+3),components=bytes[body+5];
          require(precision===8&&[1,3,4].includes(components)&&length===8+3*components);
          componentIds=new Set();for(let at=body+6;at<end;at+=3)componentIds.add(bytes[at]);
          require(componentIds.size===components);size=dimensions(width,height);
        }else if(marker===0xE2)require(!(bodyLength>=4&&[77,80,70,0].every((value,i)=>bytes[body+i]===value)));
        else if(marker===0xDD)require(length===4);
        else if(marker===0xDA){
          require(size!==null&&bodyLength>=4);
          const components=bytes[body];
          require(components>=1&&components<=componentIds.size&&length===6+2*components);
          const selectors=new Set();for(let at=body+1;at<body+1+2*components;at+=2)selectors.add(bytes[at]);
          require(selectors.size===components&&Array.from(selectors).every(value=>componentIds.has(value)));
          sawScan=true;offset=end;
          // Only locate real markers; stuffed bytes/restarts stay in the scan.
          while(offset<bytes.length){
            if(bytes[offset]!==255){offset++;continue;}
            const markerStart=offset;
            while(offset<bytes.length&&bytes[offset]===255)offset++;
            require(offset<bytes.length);
            if(bytes[offset]===0||bytes[offset]>=0xD0&&bytes[offset]<=0xD7){offset++;continue;}
            offset=markerStart;break;
          }
          continue;
        }
        offset=end;
      }
      require(false);
    }else require(false);
  }
  // End bounded image preflight.
  async function validateBundle(input, cryptoApi = root.crypto) {
    const raw = typeof input === 'string' ? input : JSON.stringify(input);
    requireValue(typeof raw === 'string' && new TextEncoder().encode(raw).length <= MAX_BUNDLE, 'Tasarım paketi çok büyük.');
    let bundle;
    try { bundle = JSON.parse(raw); } catch (_) { throw new PanelError('invalid_bundle', 'Tasarım paketi okunamadı.'); }
    requireValue(bundle?.kind === 'idemind.design-panel' && bundle.schema_version === 1, 'Desteklenmeyen tasarım paketi.');
    requireValue(identifier(bundle.project_id) && identifier(bundle.brand_id) && identifier(bundle.selected_artifact_id), 'Proje kimliği eksik.');
    requireValue(Number.isSafeInteger(bundle.observed_project_revision) && bundle.observed_project_revision > 0, 'Proje sürümü eksik.');
    requireValue(typeof bundle.title === 'string' && bundle.title.length <= 500, 'Proje adı geçersiz.');
    requireValue(Array.isArray(bundle.versions) && bundle.versions.length > 0 && bundle.versions.length <= MAX_VERSIONS, 'Bir ile sekiz tasarım sürümü gerekli.');
    const seen = new Set(), previewHashes = new Set();
    let previewPixels = 0;
    async function checkPreview(preview) {
      requireValue(hash(preview?.sha256) && typeof preview?.data_url === 'string' && preview.data_url.length <= 1400000, 'Önizleme bilgisi geçersiz.');
      const match = /^data:image\/(png|jpeg);base64,([A-Za-z0-9+/]+={0,2})$/.exec(preview.data_url);
      requireValue(match && match[2].length % 4 === 0, 'Yalnızca yerel PNG veya JPEG önizlemeleri açılabilir.');
      let bytes;
      try { bytes = Uint8Array.from(atob(match[2]), c => c.charCodeAt(0)); } catch (_) { throw new PanelError('invalid_bundle', 'Önizleme okunamadı.'); }
      requireValue(bytes.length <= 1000000, 'Önizleme biçimi uyuşmuyor.');
      let size;try { size = previewDimensions(bytes, 'image/'+match[1]); }
      catch (_) { throw new PanelError('invalid_bundle', 'Önizleme biçimi veya piksel sınırı geçersiz.'); }
      const actual = Array.from(new Uint8Array(await cryptoApi.subtle.digest('SHA-256', bytes)), n => n.toString(16).padStart(2, '0')).join('');
      requireValue(actual === preview.sha256 && typeof preview.derived === 'boolean', 'Önizleme dosyası değişmiş.');
      if (!previewHashes.has(actual)) {
        previewPixels += size[0]*size[1];
        requireValue(previewPixels <= 40000000, 'Tasarım paketinin toplam önizleme piksel sınırı aşıldı.');
        previewHashes.add(actual);
      }
      return {data_url:preview.data_url,sha256:preview.sha256,derived:preview.derived};
    }
    for (const version of bundle.versions) {
      requireValue(identifier(version.artifact_id) && !seen.has(version.artifact_id) && hash(version.sha256), 'Sürüm kimliği uyuşmuyor.');
      seen.add(version.artifact_id);
      requireValue(typeof version.name === 'string' && version.name.length <= 200 && typeof version.uri === 'string' && version.uri.length <= 2000, 'Dosya referansı eksik.');
      requireValue(Number.isSafeInteger(version.version) && version.version > 0, 'Sürüm numarası geçersiz.');
      version.preview=await checkPreview(version.preview);
      requireValue(version.preview.derived || version.preview.sha256 === version.sha256, 'Özgün dosya hash’i uyuşmuyor.');
      if(version.pages!==undefined) {
        requireValue(Array.isArray(version.pages)&&version.pages.length>0&&version.pages.length<=MAX_PAGES
          &&version.page_count===version.pages.length,'Belgenin tüm sayfaları ve doğru sayfa sayısı gerekli.');
        requireValue(['page','frame','view','artboard'].includes(version.page_unit||'page'),'Sayfa türü geçersiz.');
        const pages=[];
        for(const [i,page] of version.pages.entries()) {
          requireValue(page?.page_number===i+1,'Sayfa sırası veya kimliği uyuşmuyor.');
          const preview=await checkPreview(page.preview);
          requireValue(preview.derived,'Belge sayfası türetilmiş pasif önizleme olmalı.');
          pages.push({page_number:i+1,preview});
        }
        requireValue(pages[0].preview.data_url===version.preview.data_url&&pages[0].preview.sha256===version.preview.sha256,'Kapak ve ilk sayfa uyuşmuyor.');
        version.pages=pages;
      }
    }
    requireValue(seen.has(bundle.selected_artifact_id), 'Gösterilecek sürüm bulunamadı.');
    if(bundle.selected_page_number!==undefined) {
      const selected=bundle.versions.find(v=>v.artifact_id===bundle.selected_artifact_id);
      requireValue(Number.isSafeInteger(bundle.selected_page_number)&&bundle.selected_page_number>=1
        &&bundle.selected_page_number<=(selected.page_count||1),'Açılacak sayfa bulunamadı.');
    }
    let sourceContext;
    if(bundle.source_context!==undefined) {
      const s=bundle.source_context;
      requireValue(s?.schema_version===1&&s.brand_id===bundle.brand_id&&s.project_id===bundle.project_id&&Number.isSafeInteger(s.revision)&&s.revision>0,'Kaynak kapsamı uyuşmuyor.');
      requireValue(Array.isArray(s.sources)&&s.sources.length<=50,'Kaynak listesi geçersiz.');
      const ids=new Set();
      sourceContext={schema_version:1,revision:s.revision,brand_id:s.brand_id,project_id:s.project_id,persistent_watcher_active:false,freshness:'saved_observation_only',sources:s.sources.map(row=>{
        requireValue(identifier(row.source_id)&&!ids.has(row.source_id)&&typeof row.label==='string'&&row.label.length<=200,'Kaynak kimliği geçersiz.');ids.add(row.source_id);
        requireValue(['available','unknown','missing','offline','stale'].includes(row.state),'Kaynak durumu geçersiz.');
        const prefixes={local_file:['workspace:'],drive_file:['drive:'],mail:['outlook:','gmail:']};
        requireValue(typeof row.reference==='string'&&row.reference.length<=1000&&prefixes[row.kind]?.some(p=>row.reference.startsWith(p))&&!/[\x00-\x20\x7f?&#\\]/.test(row.reference),'Kaynak referansı geçersiz.');
        const tail=row.reference.split(':').slice(1).join(':');
        requireValue(tail&&!tail.includes(':')&&!tail.split('/').some(p=>['','.','..'].includes(p)),'Kaynak yolu geçersiz.');
        return {source_id:row.source_id,kind:row.kind,label:row.label,reference:row.reference,state:row.state,pending_review:row.pending_review===true,saved_file_only:row.kind==='local_file'};
      })};
    }
    let interactionContext;
    if(bundle.interaction_context!==undefined) {
      const data=bundle.interaction_context;
      requireValue(data?.schema_version===1&&data.brand_id===bundle.brand_id&&data.project_id===bundle.project_id
        &&Array.isArray(data.alternative_groups)&&data.alternative_groups.length<=4,'Alternatiflerin çalışma kapsamı uyuşmuyor.');
      const groups=new Set();
      interactionContext={schema_version:1,brand_id:bundle.brand_id,project_id:bundle.project_id,
        alternative_groups:data.alternative_groups.map(group=>{
          requireValue(identifier(group?.group_id)&&!groups.has(group.group_id)&&typeof group.label==='string'&&group.label.length<=200
            &&['current_request','reported_trace'].includes(group.basis)&&Array.isArray(group.artifact_ids)
            &&group.artifact_ids.length>=2&&group.artifact_ids.length<=MAX_VERSIONS
            &&new Set(group.artifact_ids).size===group.artifact_ids.length&&group.artifact_ids.every(id=>seen.has(id)),
            'Yalnız gerçek, hazırlanmış alternatifler gösterilebilir.');
          groups.add(group.group_id);
          return {group_id:group.group_id,label:group.label,basis:group.basis,artifact_ids:[...group.artifact_ids]};
        })};
    }
    let workContext;
    if(bundle.work_context!==undefined) {
      const data=bundle.work_context;
      requireValue(data?.schema_version===1&&data.brand_id===bundle.brand_id&&data.project_id===bundle.project_id
        &&typeof data.checked_at==='string'&&Number.isFinite(Date.parse(data.checked_at))
        &&typeof data.expires_at==='string'&&Number.isFinite(Date.parse(data.expires_at))
        &&Date.parse(data.expires_at)>Date.parse(data.checked_at)&&Date.parse(data.expires_at)-Date.parse(data.checked_at)<=300000,
        'Çalışma kontrolünün kapsamı veya güncelliği uyuşmuyor.');
      requireValue(['verified','boundary_only'].includes(data.evidence)&&typeof data.delivery_ready==='boolean'
        &&typeof data.preparation_ready==='boolean'&&Array.isArray(data.next_steps)&&data.next_steps.length<=100
        &&Array.isArray(data.deliverables)&&data.deliverables.length<=100,'Teslim kontrolü geçersiz.');
      requireValue(data.evidence==='verified'||!data.delivery_ready,'Sınır kontrolü teslim onayı değildir.');
      const master=data.current_master;
      requireValue(master&&typeof master.state==='string'&&['unselected','available','missing','unstable','unavailable'].includes(master.state)
        &&(master.artifact_id===null||identifier(master.artifact_id))&&(master.sha256===null||hash(master.sha256))
        &&(master.reference===null||(typeof master.reference==='string'&&master.reference.startsWith('workspace:')
          &&master.reference.length<=2000&&!/[\x00-\x1f\x7f?&#\\]/.test(master.reference)))
        &&typeof master.changed_since_selection==='boolean','Güncel ana dosya bilgisi geçersiz.');
      requireValue(master.state!=='available'||(hash(master.sha256)&&identifier(master.artifact_id)&&master.reference),'Ana dosya hash bilgisi eksik.');
      requireValue(master.pending_analysis===undefined||typeof master.pending_analysis==='boolean','Ana dosya inceleme durumu geçersiz.');
      workContext={schema_version:1,brand_id:bundle.brand_id,project_id:bundle.project_id,checked_at:data.checked_at,
        expires_at:data.expires_at,evidence:data.evidence,delivery_ready:data.delivery_ready,preparation_ready:data.preparation_ready,
        current_master:{artifact_id:master.artifact_id,reference:master.reference,sha256:master.sha256,state:master.state,
          changed_since_selection:master.changed_since_selection,pending_analysis:master.pending_analysis??master.changed_since_selection},
        next_steps:data.next_steps.map(step=>{requireValue(identifier(step?.code),'Teslim adımı geçersiz.');return {code:step.code};}),
        deliverables:data.deliverables.map(row=>{requireValue(identifier(row?.requirement_id)&&typeof row.label==='string'
          &&row.label.length<=200&&identifier(row.state)&&['required','held'].includes(row.status),'Teslim satırı geçersiz.');
          return {requirement_id:row.requirement_id,label:row.label,state:row.state,status:row.status};})};
    }
    // Own only validated fields; unknown source keys never become tool arguments.
    return {kind: bundle.kind, schema_version: 1, brand_id: bundle.brand_id, project_id: bundle.project_id,
      title: bundle.title, observed_project_revision: bundle.observed_project_revision,
      selected_artifact_id: bundle.selected_artifact_id, ...(sourceContext?{source_context:sourceContext}:{}),
      ...(interactionContext?{interaction_context:interactionContext}:{}),...(workContext?{work_context:workContext}:{}),
      ...(bundle.selected_page_number!==undefined?{selected_page_number:bundle.selected_page_number}:{}),
      versions: bundle.versions.map(v => ({artifact_id: v.artifact_id, sha256: v.sha256, name: v.name,
        uri: v.uri, version: v.version, preview: v.preview,
        ...(v.pages?{pages:v.pages,page_count:v.page_count,page_unit:v.page_unit||'page'}:{})}))};
  }
  function verifyArtifact(bundle, version, artifact) {
    if (!artifact || artifact.id !== version.artifact_id || artifact.project_id !== bundle.project_id
        || artifact.brand_id !== bundle.brand_id || artifact.sha256 !== version.sha256 || artifact.uri !== version.uri) {
      throw new PanelError('scope_mismatch', 'Bu önizleme, bağlı hesaptaki tasarım sürümüyle eşleşmiyor.');
    }
    const source=artifact.source_assurance;
    if(source&&['reference_only','unavailable'].includes(source.state))
      throw new PanelError('artwork_source_unavailable','Bu kayıt bir ekran görüntüsü referansı; gerçek tasarım henüz doğrulanamadı.');
    if(source?.state==='visual_match_reported'){
      const saved=artifact.recovered_preview_binding;
      const previews=[version.preview,...(version.pages||[]).map(page=>page.preview)];
      if(previews.some(preview=>preview.sha256!==artifact.sha256&&
        !(saved?.sha256===preview.sha256&&
          ((saved.retention==='until_account_deletion'&&saved.expires_at===null)||
            (Number.isFinite(saved.expires_at)&&saved.expires_at>Date.now()/1000)))))
        throw new PanelError('artwork_source_unavailable','Kurtarılan tasarımın önizlemesi gerçek dosyaya bağlı değil.');
    }
    // Display metadata comes only from the registered artifact after exact
    // identity/hash verification. External bundle labels never become authority.
    delete version.design_version;delete version.artifact_sequence;
    if(artifact.design_version!==undefined)version.design_version=JSON.parse(JSON.stringify(artifact.design_version));
    if(Number.isSafeInteger(artifact.artifact_sequence)&&artifact.artifact_sequence>0)version.artifact_sequence=artifact.artifact_sequence;
  }
  class PanelController {
    constructor(callTool, cryptoApi = root.crypto) {
      this.callTool = callTool; this.crypto = cryptoApi; this.drafts = new Map(); this.bundle = null;
      this.project = null; this.selected = null; this.busy = false; this.epoch = 0;
      this.closed=false;
      this.pagePositions=new Map();
      this.views=new Map();this.comparison={enabled:false,artifact_id:null,page_number:1,linked:true,mode:'overlay'};
      this.dirtyDrafts=new Set();this.knownFeedback=new Map();this.feedbackReadFailures=0;
    }
    assertActive(epoch=this.epoch) {
      if(this.closed||epoch!==this.epoch)throw new PanelError('superseded','Bu görünüm kapandı veya değişti.');
    }
    dispose() { this.closed=true; this.epoch++; }
    async call(name, args) {
      const epoch=this.epoch;this.assertActive(epoch);
      const result=await this.callTool(name,args);
      this.assertActive(epoch);return unwrap(result);
    }
    async verify(bundle, version) {
      const project = await this.call('get_project', {project_id: bundle.project_id});
      if (project?.id !== bundle.project_id || project?.brand_id !== bundle.brand_id || !Number.isSafeInteger(project.revision)
          || project.revision < bundle.observed_project_revision) {
        throw new PanelError('scope_mismatch', 'Proje bilgisi değişmiş. Tasarımı sohbetten yeniden açın.');
      }
      let artifact = project.artifacts?.find(item => item.id === version.artifact_id);
      if (!artifact) artifact = await this.call('get_artifact', {artifact_id: version.artifact_id});
      verifyArtifact(bundle, version, artifact);
      return project;
    }
    async load(input) {
      this.assertActive();
      if (this.busy) throw new PanelError('busy', 'Not kaydı tamamlanana kadar bekleyin.');
      const epoch = ++this.epoch;
      this.bundle = null; this.project = null; this.selected = null;
      const bundle = await validateBundle(input, this.crypto);
      this.assertActive(epoch);
      let project;
      project = await this.call('get_project', {project_id: bundle.project_id});
      if (project?.id !== bundle.project_id || project.brand_id !== bundle.brand_id
          || !Number.isSafeInteger(project.revision) || project.revision < bundle.observed_project_revision)
        throw new PanelError('scope_mismatch', 'Proje bilgisi değişmiş. Tasarımı sohbetten yeniden açın.');
      for (const version of bundle.versions) {
        const artifact = project.artifacts?.find(item => item.id === version.artifact_id)
          || await this.call('get_artifact', {artifact_id: version.artifact_id});
        verifyArtifact(bundle, version, artifact);
      }
      if (epoch !== this.epoch) throw new PanelError('superseded', 'Daha yeni bir tasarım açıldı.');
      this.bundle = bundle; this.project = project; this.selected = bundle.selected_artifact_id;
      const remembered=this.views.get(scopeKey(bundle));
      const rememberedVersion=bundle.versions.find(v=>v.artifact_id===remembered?.artifact_id&&v.sha256===remembered.sha256);
      const reviewingOlder=remembered&&remembered.artifact_id!==remembered.bundle_selected_artifact_id;
      const restoreView=rememberedVersion&&(reviewingOlder||(remembered.observed_project_revision>=bundle.observed_project_revision
        &&remembered.bundle_selected_artifact_id===bundle.selected_artifact_id))
        &&(rememberedVersion.pages?.find(p=>p.page_number===remembered.page_number)?.preview||rememberedVersion.preview).sha256===remembered.page_preview_sha256;
      if(restoreView)this.selected=rememberedVersion.artifact_id;
      const number=restoreView?remembered.page_number:bundle.selected_page_number||1;
      this.pagePositions.set(this.artifactKey(),Math.min(number,this.version().page_count||1));
      this.comparison=restoreView?{...remembered.comparison}:{enabled:false,artifact_id:null,page_number:1,linked:true,mode:'overlay'};
      if(!this.comparisonVersion(this.comparison.artifact_id))this.comparison.artifact_id=this.comparisonVersion()?.artifact_id||null;
      this.rememberView();
      await this.refreshKnownFeedback();
      return bundle;
    }
    clear() {
      if (this.busy) throw new PanelError('busy', 'Not kaydı sürüyor.');
      this.epoch++; this.bundle=null; this.project=null; this.selected=null;
      // Draft keys retain project/artifact/hash ownership across a view switch.
    }
    async refresh(project) {
      if(this.busy)throw new PanelError('busy','Not kaydı sürüyor.');
      const epoch=this.epoch,bundle=this.bundle;
      if(!bundle)throw new PanelError('no_selection','Önce bir tasarım açın.');
      project=project||await this.call('get_project',{project_id:bundle.project_id});
      if(project?.id!==bundle.project_id||project.brand_id!==bundle.brand_id||!Number.isSafeInteger(project.revision)||project.revision<bundle.observed_project_revision)
        throw new PanelError('scope_mismatch','Proje kapsamı veya sürümü uyuşmuyor.');
      for(const version of bundle.versions){
        const artifact=project.artifacts?.find(item=>item.id===version.artifact_id)||await this.call('get_artifact',{artifact_id:version.artifact_id});
        verifyArtifact(bundle,version,artifact);
      }
      if(epoch!==this.epoch||bundle!==this.bundle)throw new PanelError('superseded','Daha yeni bir tasarım açıldı.');
      this.project=project;
      await this.refreshKnownFeedback();
      return project;
    }
    version() { return this.bundle?.versions.find(item => item.artifact_id === this.selected); }
    pageNumber() { const n=this.pagePositions.get(this.artifactKey())||1;return n<=(this.version()?.page_count||1)?n:1; }
    pagePreview(version=this.version(),number=this.pageNumber()) {return version?.pages?version.pages.find(p=>p.page_number===number)?.preview: (number===1?version?.preview:null);}
    selectPage(number) {
      if(this.busy)throw new PanelError('busy','Not kaydı tamamlanana kadar bekleyin.');
      if(!Number.isSafeInteger(number)||number<1||number>(this.version()?.page_count||1))throw new PanelError('scope_mismatch','Sayfa bulunamadı.');
      this.pagePositions.set(this.artifactKey(),number);
      this.rememberView();
    }
    displayedContext() {
      const version = this.version(), bundle = this.bundle;
      if (!version || !this.project) return null;
      return {project_id: bundle.project_id, brand_id: bundle.brand_id,
        displayed_artifact_id: version.artifact_id, artifact_sha256: version.sha256,
        artifact_uri: version.uri, version: version.version, observed_project_revision: this.project.revision,
        latest_artifact_id: this.project.decision_context?.latest_artifact?.id || null,
        displayed_page_number:this.pageNumber(),page_count:version.page_count||1,
        displayed_page_unit:version.page_unit||'page',
        page_preview_sha256:this.pagePreview()?.sha256,
        intent: 'view_only', final_selection: false, revision_requested: false,
        panel_view:this.viewState()};
    }
    comparisonVersion(id) {
      const versions = [...(this.bundle?.versions || [])].sort((a,b) => a.version - b.version);
      const others = versions.filter(item => item.artifact_id !== this.selected);
      if (id) return others.find(item => item.artifact_id === id);
      return others.filter(item => item.version < this.version()?.version).at(-1) || others[0];
    }
    artifactKey() { const v = this.version(); return v ? JSON.stringify([this.bundle.project_id,v.artifact_id,v.sha256]) : null; }
    key() {const v=this.version();return v?.pages?JSON.stringify([this.bundle.project_id,v.artifact_id,v.sha256,this.pageNumber(),this.pagePreview().sha256]):this.artifactKey();}
    select(id) {
      if (this.busy) throw new PanelError('busy', 'Not kaydı tamamlanana kadar bekleyin.');
      if (!this.bundle?.versions.some(item => item.artifact_id === id)) throw new PanelError('scope_mismatch', 'Sürüm bulunamadı.');
      this.selected = id;
      if(!this.comparison.enabled||!this.comparisonVersion(this.comparison.artifact_id))
        this.comparison.artifact_id=this.comparisonVersion()?.artifact_id||null;
      if(this.comparison.artifact_id===id)this.comparison.artifact_id=this.comparisonVersion()?.artifact_id||null;
      this.rememberView();
    }
    draft() {
      const key = this.key();
      if (!key) throw new PanelError('no_selection', 'Önce bir tasarım açın.');
      if (!this.drafts.has(key)) this.drafts.set(key, {text: '', request_key: null, receipt: null,handoff:null});
      return this.drafts.get(key);
    }
    setText(text) {
      if (this.busy) throw new PanelError('busy', 'Not kaydı sürüyor.');
      const draft = this.draft();
      if (text !== draft.text) { draft.text = text; draft.request_key = null; draft.receipt = null;draft.handoff=null;this.dirtyDrafts.add(this.key()); }
    }
    viewState() {
      const version=this.version();
      if(!version)return null;
      return {brand_id:this.bundle.brand_id,project_id:this.bundle.project_id,artifact_id:version.artifact_id,sha256:version.sha256,
        page_number:this.pageNumber(),page_preview_sha256:this.pagePreview()?.sha256,
        observed_project_revision:this.project?.revision||this.bundle.observed_project_revision,
        bundle_selected_artifact_id:this.bundle.selected_artifact_id,comparison:{...this.comparison}};
    }
    rememberView() {const view=this.viewState();if(view)this.views.set(scopeKey(this.bundle),view);}
    setComparison(changes) {
      if(this.busy)throw new PanelError('busy','Aktarım veya not kaydı sürüyor.');
      const next={...this.comparison,...changes};
      if(typeof next.enabled!=='boolean'||typeof next.linked!=='boolean'||!['overlay','side_by_side'].includes(next.mode)
        ||(next.artifact_id!==null&&!this.comparisonVersion(next.artifact_id))
        ||!Number.isSafeInteger(next.page_number)||next.page_number<1||next.page_number>MAX_PAGES)
        throw new PanelError('scope_mismatch','Karşılaştırma hedefi bulunamadı.');
      this.comparison=next;this.rememberView();
    }
    restoreViews(value) {
      for(const view of Array.isArray(value?.views)?value.views.slice(-20):[]) {
        if(!view||!identifier(view.brand_id)||!identifier(view.project_id)||!identifier(view.artifact_id)||!hash(view.sha256)
          ||!Number.isSafeInteger(view.page_number)||view.page_number<1||view.page_number>MAX_PAGES
          ||!hash(view.page_preview_sha256)||!Number.isSafeInteger(view.observed_project_revision)||view.observed_project_revision<1)continue;
        if(!identifier(view.bundle_selected_artifact_id))continue;
        const comparison=view.comparison||{};
        if(typeof comparison.enabled!=='boolean'||typeof comparison.linked!=='boolean'||!['overlay','side_by_side'].includes(comparison.mode)
          ||(comparison.artifact_id!==null&&!identifier(comparison.artifact_id))||!Number.isSafeInteger(comparison.page_number)
          ||comparison.page_number<1||comparison.page_number>MAX_PAGES)continue;
        this.views.set(scopeKey(view),{brand_id:view.brand_id,project_id:view.project_id,artifact_id:view.artifact_id,sha256:view.sha256,
          page_number:view.page_number,page_preview_sha256:view.page_preview_sha256,observed_project_revision:view.observed_project_revision,
          bundle_selected_artifact_id:view.bundle_selected_artifact_id,
          comparison:{enabled:comparison.enabled,artifact_id:comparison.artifact_id,page_number:comparison.page_number,linked:comparison.linked,mode:comparison.mode}});
      }
    }
    restore(value) {
      this.restoreViews(value);
      this.restoreFeedbackReferences(value);
      if (!value || !Array.isArray(value.drafts) || value.drafts.length > 20) return;
      for (const item of value.drafts) {
        if (!Array.isArray(item) || item.length !== 2) continue;
        let [key, draft] = item;
        try {
          if(key?.startsWith('[')){const ids=JSON.parse(key);if(!Array.isArray(ids)||![3,5].includes(ids.length)||!identifier(ids[0])||!identifier(ids[1])||!hash(ids[2])||(ids.length===5&&(!Number.isSafeInteger(ids[3])||ids[3]<1||ids[3]>MAX_PAGES||!hash(ids[4]))))continue;key=JSON.stringify(ids);}
          else {const legacy=/^([^:]+):([^:]+):([a-f0-9]{64})$/.exec(key);if(!legacy)continue;key=JSON.stringify(legacy.slice(1));}
        }catch(_){continue;}
        if (typeof key === 'string' && key.length <= 500 && typeof draft?.text === 'string'
            && Array.from(draft.text).length <= 2000 && !draft.text.includes('\0')
            && (draft.request_key === null || /^panel-note-[a-f0-9-]{36}$/.test(draft.request_key))) {
          if(this.dirtyDrafts.has(key))continue;
          const handoff=draft.handoff;
          this.drafts.set(key, {text: draft.text, request_key: draft.request_key, receipt: null,
            handoff:handoff&&/^panel-revision-[a-f0-9-]{36}$/.test(handoff.request_id)&&['sending','transferred','uncertain','rejected'].includes(handoff.state)
              ?{request_id:handoff.request_id,state:handoff.state==='sending'?'uncertain':handoff.state}:null});
        }
      }
    }
    restoreFeedbackReferences(value) {
      for(const ref of Array.isArray(value?.feedback_references)?value.feedback_references.slice(-20):[]) {
        if(!identifier(ref?.feedback_id)||!identifier(ref.brand_id)||!identifier(ref.project_id)
          ||!identifier(ref.artifact_id)||!hash(ref.artifact_sha256))continue;
        const view=ref.view_ref;
        if(view&&(!hash(view.artifact_sha256)||view.artifact_sha256!==ref.artifact_sha256||!hash(view.preview_sha256)
          ||!Number.isSafeInteger(view.page_number)||!Number.isSafeInteger(view.page_count)
          ||view.page_number<1||view.page_number>view.page_count||view.page_count>MAX_PAGES))continue;
        this.knownFeedback.set(ref.feedback_id,{feedback_id:ref.feedback_id,brand_id:ref.brand_id,project_id:ref.project_id,
          artifact_id:ref.artifact_id,artifact_sha256:ref.artifact_sha256,
          ...(view?{view_ref:{artifact_sha256:view.artifact_sha256,preview_sha256:view.preview_sha256,page_number:view.page_number,page_count:view.page_count}}:{})});
      }
    }
    feedbackMatches(note,version=this.version(),number=this.pageNumber()) {
      if(!note||!version||note.project_id!==this.bundle?.project_id||note.brand_id!==this.bundle?.brand_id
        ||note.artifact_id!==version.artifact_id||typeof note.text!=='string')return false;
      const view=note.view_ref;
      return !view||(view.artifact_sha256===version.sha256&&view.page_number===number
        &&view.page_count===version.page_count&&view.preview_sha256===this.pagePreview(version,number)?.sha256);
    }
    async refreshKnownFeedback() {
      let project=this.project;const bundle=this.bundle,epoch=this.epoch;
      if(!project||!bundle)return;
      this.feedbackReadFailures=0;
      const missing=Array.from(this.knownFeedback.values()).filter(ref=>ref.project_id===bundle.project_id&&ref.brand_id===bundle.brand_id
        &&bundle.versions.some(v=>v.artifact_id===ref.artifact_id&&v.sha256===ref.artifact_sha256)
        &&!project.feedback?.some(n=>n.id===ref.feedback_id)).slice(-20);
      for(const ref of missing) {
        try {
          const note=await this.call('get_feedback',{feedback_id:ref.feedback_id});
          if(epoch!==this.epoch||project!==this.project)return;
          const version=bundle.versions.find(v=>v.artifact_id===ref.artifact_id);
          if(note?.id!==ref.feedback_id||!this.feedbackMatches(note,version,ref.view_ref?.page_number||1)
            ||(ref.view_ref?Object.entries(ref.view_ref).some(([key,value])=>note.view_ref?.[key]!==value):!!note.view_ref))
            throw new PanelError('scope_mismatch','Önceki notun sürüm bağı doğrulanamadı.');
          this.project={...this.project,feedback:[...(this.project.feedback||[]),note]};
          project=this.project;
          // Only a fresh scoped read restores an old note body.
        }catch(_){if(epoch===this.epoch)this.feedbackReadFailures++;}
      }
    }
    state() {this.rememberView();return {schema_version:2,drafts:Array.from(this.drafts).slice(-20).map(([key,v])=>[key,{text:v.text,request_key:v.request_key,handoff:v.handoff||null}]),views:Array.from(this.views.values()).slice(-20),feedback_references:Array.from(this.knownFeedback.values()).slice(-20)};}
    revisionMessage(text,requestId=null) {
      if(typeof text!=='string'||!text.trim()||Array.from(text).length>2000||text.includes('\0'))
        throw new PanelError('invalid_note','Serbest revizyon isteğini aynı sohbette veya bu notta yaz.');
      const context=this.displayedContext();
      if(!context)throw new PanelError('no_selection','Önce gerçek tasarım sürümünü aç.');
      return {role:'user',content:[{type:'text',text},{type:'text',text:'Bu güncel kullanıcı isteğini aşağıdaki görüntülenen tasarım sürümüne uygula. '+
        'Kaynak/hash/sayfa bağını doğrula; gerçek yeni dosya üretmeden değişiklik tamamlandı deme. Bu istek not kaydı veya final onayı değildir.\n'+
        JSON.stringify({...context,intent:'revision_request',revision_requested:true,final_selection:false,...(requestId?{request_id:requestId}:{})})}]};
    }
    async handoffRevision(sendMessage, persistState) {
      this.assertActive();
      if(this.busy)throw new PanelError('busy','Aktarım veya not kaydı sürüyor.');
      const draft=this.draft(),version=this.version(),bundle=this.bundle,epoch=this.epoch;
      if(['sending','transferred','uncertain'].includes(draft.handoff?.state))throw new PanelError('already_transferred','Bu isteğin sohbet aktarımını kontrol et. Yeni revizyon için isteğini güncelle.');
      this.revisionMessage(draft.text);
      this.busy=true;
      const requestId=draft.handoff?.request_id||'panel-revision-'+this.crypto.randomUUID();
      let dispatched=false;
      try {
        this.project=await this.verify(bundle,version);
        this.assertActive(epoch);
        const message=this.revisionMessage(draft.text,requestId);
        // Write-ahead barrier: a reopened view treats an interrupted send as uncertain.
        draft.handoff={request_id:requestId,state:'sending'};
        if(typeof persistState!=='function')throw new PanelError('persistence_unavailable','Aktarım durumu korunamadı. İsteği aynı sohbete kopyala.');
        await persistState();
        this.assertActive(epoch);
        dispatched=true;
        const result=await sendMessage(message);
        this.assertActive(epoch);
        const valid=result!==null&&typeof result==='object'&&!Array.isArray(result)
          &&Object.keys(result).every(key=>key==='isError')
          &&(result.isError===undefined||typeof result.isError==='boolean');
        if(!valid)throw new PanelError('invalid_receipt','Aktarım sonucu doğrulanamadı. Aynı sohbeti kontrol et.');
        if(result.isError===true)throw new PanelError('handoff_rejected','Sohbet aktarımı kabul edilmedi; isteğin notta duruyor.');
        draft.handoff={request_id:requestId,state:'transferred'};
        await persistState();
        this.assertActive(epoch);
        return {state:'transferred',request_id:requestId,artifact_id:version.artifact_id,artifact_sha256:version.sha256,
          page_number:this.pageNumber(),revision_completed:false,feedback_saved:false,final_selection:false};
      } catch(error) {
        // Only an explicit negative receipt permits a deliberate retry after dispatch.
        if(!this.closed&&epoch===this.epoch) {
          draft.handoff={request_id:requestId,state:dispatched&&error.code!=='handoff_rejected'?'uncertain':'rejected'};
          if(typeof persistState==='function')try{await persistState();}catch(_){}
        }
        throw error;
      } finally {this.busy=false;if(!this.closed)this.rememberView();}
    }
    async save() {
      this.assertActive();
      if (this.busy) throw new PanelError('busy', 'Not kaydı sürüyor.');
      const draft = this.draft(), version = this.version(), bundle = this.bundle;
      if (!draft.text.trim() || Array.from(draft.text).length > 2000 || draft.text.includes('\0')) {
        throw new PanelError('invalid_note', '1–2000 karakterlik bir not yazın.');
      }
      if (!draft.request_key) draft.request_key = 'panel-note-' + this.crypto.randomUUID();
      this.busy = true;
      try {
        for (let attempt = 0; attempt < 2; attempt++) {
          const project = await this.verify(bundle, version);
          const args = {project_id: bundle.project_id, artifact_id: version.artifact_id, text: draft.text,
            request_key: draft.request_key, expected_revision: project.revision};
          if(version.pages)args.view_ref={artifact_sha256:version.sha256,preview_sha256:this.pagePreview().sha256,page_number:this.pageNumber(),page_count:version.page_count};
          try {
            const receipt = await this.call('record_feedback', args);
            if (!identifier(receipt?.id) || receipt.project_id !== bundle.project_id || receipt.brand_id !== bundle.brand_id
                || receipt.artifact_id !== version.artifact_id || receipt.text !== draft.text
                || !Number.isSafeInteger(receipt.project_revision)) {
              throw new PanelError('invalid_receipt', 'Kayıt sonucu doğrulanamadı. Aynı notu yeniden deneyin.');
            }
            if(args.view_ref&&Object.entries(args.view_ref).some(([key,value])=>receipt.view_ref?.[key]!==value))throw new PanelError('invalid_receipt','Sayfa notunun konumu doğrulanamadı. Aynı notu yeniden deneyin.');
            draft.receipt = receipt;
            this.restoreFeedbackReferences({feedback_references:[{feedback_id:receipt.id,brand_id:bundle.brand_id,project_id:bundle.project_id,
              artifact_id:version.artifact_id,artifact_sha256:version.sha256,...(receipt.view_ref?{view_ref:receipt.view_ref}:{})}]});
            this.project = {...project, revision: Math.max(project.revision, receipt.project_revision),
              feedback: [receipt, ...(project.feedback || []).filter(item => item.id !== receipt.id)]};
            return receipt;
          } catch (error) { if (error.code !== 'revision_conflict' || attempt === 1) throw error; }
        }
      } finally { this.busy = false; }
    }
  }
  const api = {PanelController, PanelError, unwrap, validateBundle, verifyArtifact, pageLabel, MAX_BUNDLE, MAX_VERSIONS, MAX_PAGES};
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.IdemindPanel = api;
})(globalThis);
